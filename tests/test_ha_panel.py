"""The sidebar page's commands, diagnostics and Repairs."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.neighborhood_watch.const import DOMAIN
from .test_ha_integration import FIRST, trigger
from .helpers import _with_detector, watch  # noqa: F401 - watch is a fixture


async def test_frame_view_serves_the_saved_photo(hass, watch, hass_client):
    assert await async_setup_component(hass, "http", {})
    from custom_components.neighborhood_watch.views import FrameView

    hass.http.register_view(FrameView())
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    sid = watch["watch"].sightings()[-1]["id"]
    client = await hass_client()
    response = await client.get(f"/api/neighborhood_watch/frame/{sid}")
    assert response.status == 200
    assert response.content_type == "image/jpeg"
    assert (await client.get("/api/neighborhood_watch/frame/nope")).status == 404
    assert (await client.get("/api/neighborhood_watch/frame/..%2Fx")).status in (400, 404)


async def test_diagnostics_hide_people(hass, watch):
    from custom_components.neighborhood_watch.diagnostics import async_get_config_entry_diagnostics

    result = await async_get_config_entry_diagnostics(hass, watch["entry"])
    text = json.dumps(result, default=str)
    assert "mobile_app_ann" not in text and "person.ann" not in text and "zone.work" not in text
    assert all(p["name"] == "**REDACTED**" for p in result["options"]["people"].values())


async def test_missing_second_opinion_is_a_repairs_warning(hass, watch):
    """Without a second opinion, priority and strict animals can't be confirmed: Repairs says so."""
    from homeassistant.helpers import issue_registry as ir

    entry = watch["entry"]
    assert ir.async_get(hass).async_get_issue(DOMAIN, "no_second_opinion") is None
    hass.config_entries.async_update_entry(entry, options={**entry.options, "second_opinion": []})
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, "no_second_opinion") is not None


async def test_panel_reads_and_changes_the_vision_service(hass, watch, aioclient_mock, hass_ws_client):
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "neighborhood_watch/vision"})
    answer = await ws.receive_json()
    assert answer["result"]["error"]["code"] == "not_configured"

    await _with_detector(hass, watch, "shadow", aioclient_mock)
    aioclient_mock.get("http://vision:8765/health", json={"ok": True, "device": "GPU", "model": "trained-1"})
    aioclient_mock.get("http://vision:8765/train", json={"running": False, "settings": {"train_device": "auto"}})
    aioclient_mock.get("http://vision:8765/train/history", json=[{"round": 1, "promoted": True}])
    aioclient_mock.post("http://vision:8765/settings", json={"settings": {"train_device": "cpu"}})
    aioclient_mock.post("http://vision:8765/train", status=409, json={"error": "a training round is already running"})
    await ws.send_json({"id": 2, "type": "neighborhood_watch/vision"})
    result = (await ws.receive_json())["result"]
    assert result["health"]["device"] == "GPU" and result["history"][0]["round"] == 1 and "error" not in result
    assert "agreement" not in result  # nothing compared yet
    now = dt_util.utcnow()
    watch["entry"].runtime_data.data.setdefault("detector", {})["log"] = [  # reloaded with the detector
        {"time": (now - timedelta(days=9)).isoformat(), "kind": "miss"},  # older than a week
        {"time": now.isoformat(), "kind": "agree"},
        {"time": now.isoformat(), "kind": "agree"},
        {"time": now.isoformat(), "kind": "agree"},
        {"time": now.isoformat(), "kind": "miss"},
    ]
    await ws.send_json({"id": 3, "type": "neighborhood_watch/vision"})
    assert (await ws.receive_json())["result"]["agreement"] == {"percent": 75, "misses": 1}

    await ws.send_json({"id": 4, "type": "neighborhood_watch/vision/settings", "changes": {"train_device": "cpu"}})
    assert (await ws.receive_json())["result"]["settings"]["train_device"] == "cpu"
    sent = next(c for c in aioclient_mock.mock_calls if c[0] == "POST" and str(c[1]).endswith("/settings"))
    assert sent[2] == {"train_device": "cpu"}

    await ws.send_json({"id": 5, "type": "neighborhood_watch/vision/train"})
    answer = await ws.receive_json()
    assert not answer["success"] and "already running" in answer["error"]["message"]


async def test_panel_handles_an_older_vision_service(hass, watch, aioclient_mock, hass_ws_client):
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    aioclient_mock.get("http://vision:8765/health", json={"ok": True, "device": "CPU", "model": "megadetector"})
    aioclient_mock.get("http://vision:8765/train", json={"running": False, "enabled": True, "schedule": "sunday from 13:00"})
    aioclient_mock.get("http://vision:8765/train/history", status=404, text="404: Not Found")
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "neighborhood_watch/vision"})
    result = (await ws.receive_json())["result"]
    assert result["outdated"] and "error" not in result and result["health"]["model"] == "megadetector"


async def test_panel_roster_lists_cameras_people_and_animals(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "neighborhood_watch/roster"})
    result = (await ws.receive_json())["result"]
    assert result["loaded"] and result["entry_id"] == watch["entry"].entry_id
    assert [c["name"] for c in result["cameras"]] == ["Garage", "Yard"]
    assert [p["name"] for p in result["people"]] == ["Ann", "Bo"]
    assert [a["name"] for a in result["animals"]] == ["Luna", "Milo"]
    assert result["cameras"][0]["camera"] == "camera.garage"
    # Alerts are on the Alerts tab now: no alert switches in the lists.
    assert "critical" not in result["cameras"][0] and "critical" not in result["animals"][0]
    assert "catch_all_critical" not in result
    assert result["second_opinion"] is True and result["animals"][0]["needs_second_opinion"] is True  # priority


async def test_panel_roster_has_the_page_switches_and_a_reload_marker(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "neighborhood_watch/roster"})
    result = (await ws.receive_json())["result"]
    assert result["dataset"] is True  # saving checked photos is on unless turned off
    luna = result["animals"][0]
    assert "alerts" not in luna and luna["missing"] == "switch.luna_missing_mode"
    assert all(p["critical"] and p["critical"].startswith("switch.") for p in result["people"])
    await ws.send_json({"id": 2, "type": "neighborhood_watch/roster"})
    assert (await ws.receive_json())["result"]["loaded_at"] == result["loaded_at"]  # same run, same marker

    entry = watch["entry"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "dataset": False})
    await hass.async_block_till_done()
    await ws.send_json({"id": 3, "type": "neighborhood_watch/roster"})
    after = (await ws.receive_json())["result"]
    assert after["loaded"] and after["dataset"] is False
    assert after["loaded_at"] != result["loaded_at"]  # reloaded with the new settings


async def test_panel_stops_and_undoes_training_rounds(hass, watch, aioclient_mock, hass_ws_client):
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    aioclient_mock.post("http://vision:8765/train/stop", json={"stopping": True})
    aioclient_mock.post("http://vision:8765/train/undo", status=409, json={"error": "there is no promoted round to undo"})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "neighborhood_watch/vision/train_stop"})
    assert (await ws.receive_json())["result"] == {"stopping": True}
    await ws.send_json({"id": 2, "type": "neighborhood_watch/vision/train_undo"})
    answer = await ws.receive_json()
    assert not answer["success"] and answer["error"]["code"] == "refused"
    assert "no promoted round" in answer["error"]["message"]
    assert [str(c[1]).rsplit("/", 2)[-1] for c in aioclient_mock.mock_calls if c[0] == "POST"][-2:] == ["stop", "undo"]


async def test_every_form_the_sidebar_page_opens_is_still_in_the_menu(hass, watch):
    """The page walks the settings menu to its forms: a renamed or moved step would break it."""
    script = (Path(__file__).parent.parent / "custom_components/neighborhood_watch/frontend/neighborhood-watch-panel.js").read_text(encoding="utf-8")
    block = re.search(r"const FORMS = \{(.*?)\n\};", script, re.S).group(1)
    paths = [re.findall(r'"(\w+)"', p) for p in re.findall(r'\[("[^\[\]]*")\]', block)]
    assert len(paths) >= 6
    assert '["alerts_menu", kind, pick] : [kind, pick]' in script  # a person's and a camera's pages
    entry = watch["entry"]
    for path in [*paths, ["alerts_menu", "people"], ["cameras"]]:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        for step in path:
            result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})
        assert result["type"] is FlowResultType.FORM, path
        hass.config_entries.options.async_abort(result["flow_id"])


# --- the Alerts tab ---


async def _ask(ws, n: int, kind: str, **data):
    await ws.send_json({"id": n, "type": f"neighborhood_watch/{kind}", **data})
    return await ws.receive_json()


async def test_alerts_tab_gets_alerts_people_and_what_can_be_picked(hass, watch, hass_ws_client):
    hass.states.async_set("person.cy", "home", {"friendly_name": "Cy"})
    ws = await hass_ws_client(hass)
    result = (await _ask(ws, 1, "alerts"))["result"]
    assert result["loaded"] and [a["label"] for a in result["alerts"]][0] == "Any named animal"
    assert all(a["off"] == [] or a["ring"] for a in result["alerts"])
    ann, bo = result["people"]
    assert (ann["name"], ann["person"], ann["ring"], ann["missing_alerts"], ann["quiet_zones"]) == (
        "Ann", "person.ann", True, True, ["zone.work"])
    assert (bo["notify_service"], bo["quiet_mode"], bo["muted"]) == ("mobile_app_bo", "normal", [])
    assert result["others"] == [{"person": "person.cy", "name": "Cy", "picture": None}]  # not set up yet
    assert [c["slug"] for c in result["cameras"]] == ["garage", "yard"]
    tokens = {w["token"]: w for w in result["what"]}
    assert {"pets", "wildlife", "*", "animal:luna", "animal:milo", "pest", "unknown", "other", "motion"} <= set(tokens)
    assert tokens["animal:luna"]["label"] == "Luna" and tokens["raccoon"]["pest"] is True
    assert {"zone": "zone.work", "name": "Work"} in result["zones"]
    assert {p["service"] for p in result["phones"]} >= {"mobile_app_ann", "mobile_app_bo"}


async def test_alerts_tab_creates_changes_and_deletes_an_alert(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    entry = watch["entry"]
    bad = await _ask(ws, 1, "alerts/save", alert={"what": [], "where": ["*"]})
    assert bad["success"] is False and bad["error"]["message"] == "Pick what the alert is for."
    made = (await _ask(ws, 2, "alerts/save", alert={"what": ["animal:milo", "raccoon"], "where": ["yard"], "ring": True}))["result"]
    await hass.async_block_till_done()
    saved = next(a for a in entry.options["alert_list"] if a["id"] == made["id"])
    assert (saved["what"], saved["where"], saved["ring"], saved["sure"], saved["only"]) == (
        ["animal:milo", "raccoon"], ["yard"], True, "medium", [])
    assert hass.states.get("switch.neighborhood_watch_milo_raccoon_alert_critical").state == "on"
    count = len(entry.options["alert_list"])
    await _ask(ws, 3, "alerts/save", alert={**saved, "where": ["*"], "every": True})
    await hass.async_block_till_done()
    changed = next(a for a in entry.options["alert_list"] if a["id"] == made["id"])
    assert (changed["where"], changed["every"]) == (["*"], True) and len(entry.options["alert_list"]) == count
    assert (await _ask(ws, 4, "alerts/delete", alert_id=made["id"]))["success"]
    await hass.async_block_till_done()
    assert made["id"] not in {a["id"] for a in entry.options["alert_list"]}
    assert hass.states.get("switch.neighborhood_watch_milo_raccoon_alert_critical") is None  # its switch goes too


async def test_alerts_tab_switches_an_alert_for_one_person(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    result = (await _ask(ws, 1, "alerts"))["result"]
    pets, ann = result["alerts"][0], result["people"][0]
    assert (await _ask(ws, 2, "alerts/toggle", alert_id=pets["id"], person=ann["id"], on=False))["success"]
    result = (await _ask(ws, 3, "alerts"))["result"]
    assert result["alerts"][0]["off"] == [ann["id"]]
    await _ask(ws, 4, "alerts/toggle", alert_id=pets["id"], person=ann["id"], on=True)
    assert (await _ask(ws, 5, "alerts"))["result"]["alerts"][0]["off"] == []


async def test_alerts_tab_saves_a_persons_settings_without_a_reload(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    entry, running = watch["entry"], watch["entry"].runtime_data
    ann = (await _ask(ws, 1, "alerts"))["result"]["people"][0]
    changes = {"quiet_start": "22:00:00", "quiet_end": "06:30:00", "quiet_mode": "none", "muted": ["Raccoon"],
               "critical_volume": 3, "missing_alerts": False, "quiet_zones": ["zone.work", "nonsense"]}
    assert (await _ask(ws, 2, "person/save", person_id=ann["id"], changes=changes, ring=False))["success"]
    await hass.async_block_till_done()
    assert entry.runtime_data is running  # in effect at once
    stored = entry.options["people"][ann["id"]]
    assert (stored["quiet_start"], stored["quiet_end"], stored["quiet_mode"], stored["muted"]) == (
        "22:00:00", "06:30:00", "none", ["raccoon"])
    assert (stored["critical_volume"], stored["missing_alerts"], stored["quiet_zones"]) == (1.0, False, ["zone.work"])
    person = next(r for r in running.recipients if r.subentry_id == ann["id"])
    assert person.muted == frozenset({"raccoon"}) and person.quiet_mode == "none"
    assert running.person_critical_on(person) is False
    after = (await _ask(ws, 3, "alerts"))["result"]["people"][0]
    assert (after["ring"], after["quiet_start"], after["muted"]) == (False, "22:00:00", ["raccoon"])
    # Half a time window, or something the page doesn't own: refused, nothing saved.
    for n, bad in enumerate(({"quiet_end": None}, {"name": "Zed"}, {"notify_service": "mobile_app_nobody"}), 4):
        reply = await _ask(ws, n, "person/save", person_id=ann["id"], changes=bad)
        assert reply["success"] is False and reply["error"]["code"] == "invalid", bad
    assert entry.options["people"][ann["id"]] == stored
    # A new phone: their switch moves to it, so the integration reloads.
    assert (await _ask(ws, 9, "person/save", person_id=ann["id"], changes={"notify_service": "mobile_app_bo"}))["success"]
    await hass.async_block_till_done()
    assert entry.options["people"][ann["id"]]["notify_service"] == "mobile_app_bo" and entry.runtime_data is not running


async def test_alerts_tab_copies_one_persons_setup_to_another(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    entry = watch["entry"]
    result = (await _ask(ws, 1, "alerts"))["result"]
    (ann, bo), pets = result["people"], result["alerts"][0]
    await _ask(ws, 2, "alerts/toggle", alert_id=pets["id"], person=ann["id"], on=False)
    await _ask(ws, 3, "person/save", person_id=ann["id"], changes={"muted": ["raccoon"], "quiet_mode": "none"}, ring=False)
    assert (await _ask(ws, 4, "person/copy", source=ann["id"], target=bo["id"]))["success"]
    await hass.async_block_till_done()
    result = (await _ask(ws, 5, "alerts"))["result"]
    bo = result["people"][1]
    assert (bo["name"], bo["notify_service"], bo["person"]) == ("Bo", "mobile_app_bo", "person.bo")  # still Bo
    assert (bo["muted"], bo["quiet_mode"], bo["quiet_zones"], bo["missing_alerts"], bo["ring"]) == (
        ["raccoon"], "none", ["zone.work"], True, False)
    assert sorted(result["alerts"][0]["off"]) == sorted([ann["id"], bo["id"]])
    assert entry.options["people"][bo["id"]]["name"] == "Bo"
    same = await _ask(ws, 6, "person/copy", source=ann["id"], target=ann["id"])
    assert same["success"] is False


async def test_alerts_tab_needs_a_phone_to_add_a_person(hass, watch, hass_ws_client):
    hass.states.async_set("person.cy", "home", {"friendly_name": "Cy"})
    ws = await hass_ws_client(hass)
    reply = await _ask(ws, 1, "person/add", person="person.cy")
    assert reply["success"] is False and reply["error"]["code"] == "no_phone"
    assert len(watch["entry"].options["people"]) == 2


async def test_alerts_tab_saves_any_number_of_quiet_hours(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    entry = watch["entry"]
    bo = (await _ask(ws, 1, "alerts"))["result"]["people"][1]
    assert bo["quiet_times"] == []
    times = [{"start": "22:00", "end": "06:30"}, ["12:00:00", "13:00:00"], ["12:00", "13:00"], ["01:00", "02:00"]]
    assert (await _ask(ws, 2, "person/save", person_id=bo["id"], changes={"quiet_times": times}))["success"]
    stored = entry.options["people"][bo["id"]]
    assert stored["quiet_times"] == [["01:00:00", "02:00:00"], ["12:00:00", "13:00:00"], ["22:00:00", "06:30:00"]]
    assert (stored["quiet_start"], stored["quiet_end"]) == ("01:00:00", "02:00:00")  # the first, for Configure
    person = next(r for r in entry.runtime_data.recipients if r.subentry_id == bo["id"])
    assert len(person.quiet_times) == 3
    for n, bad in enumerate(([["10:00", "10:00"]], [["10:00", ""]], [["soon", "later"]]), 3):
        reply = await _ask(ws, n, "person/save", person_id=bo["id"], changes={"quiet_times": bad})
        assert reply["success"] is False and reply["error"]["code"] == "invalid", bad
    assert (await _ask(ws, 8, "person/save", person_id=bo["id"], changes={"quiet_times": []}))["success"]
    stored = entry.options["people"][bo["id"]]
    assert (stored["quiet_times"], stored["quiet_start"], stored["quiet_end"]) == ([], None, None)
    assert (await _ask(ws, 9, "alerts"))["result"]["people"][1]["quiet_times"] == []


async def test_alerts_tab_sends_a_test_of_one_alert_to_one_person(hass, watch, hass_ws_client):
    from .helpers import add_alert

    ws = await hass_ws_client(hass)
    made = await add_alert(hass, watch, what=["animal:milo"], where=["yard"], ring=True)
    ann, bo = (await _ask(ws, 1, "alerts"))["result"]["people"]
    result = (await _ask(ws, 2, "alerts/test", alert_id=made["id"], person=bo["id"]))["result"]
    assert result == {"sent": True, "rings": True, "why": ""}
    (sent,) = watch["sent"]
    assert (sent["to"], sent["title"]) == ("bo", "TEST · Milo — Yard")
    assert sent["data"]["push"]["interruption-level"] == "critical"
    # Ann is at work (a quiet place): it arrives, as a normal one, and says why.
    result = (await _ask(ws, 3, "alerts/test", alert_id=made["id"], person=ann["id"]))["result"]
    assert result == {"sent": True, "rings": False, "why": "quiet"}
    assert watch["sent"][-1]["data"]["push"]["interruption-level"] == "active"
    await _ask(ws, 4, "person/save", person_id=ann["id"], changes={"quiet_mode": "none"})
    result = (await _ask(ws, 5, "alerts/test", alert_id=made["id"], person=ann["id"]))["result"]
    assert result == {"sent": False, "why": "quiet"} and len(watch["sent"]) == 2
    await _ask(ws, 6, "person/save", person_id=bo["id"], changes={}, ring=False)
    result = (await _ask(ws, 7, "alerts/test", alert_id=made["id"], person=bo["id"]))["result"]
    assert result == {"sent": True, "rings": False, "why": "person"}
    gone = await _ask(ws, 8, "alerts/test", alert_id="nope", person=bo["id"])
    assert gone["success"] is False


async def test_alerts_tab_saves_schedules(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    entry = watch["entry"]
    alert = {"what": ["pets"], "where": ["*"], "start": "22:00:00", "end": "06:00:00", "days": [5, 6]}
    made = (await _ask(ws, 1, "alerts/save", alert=alert))["result"]
    await hass.async_block_till_done()
    saved = next(a for a in entry.options["alert_list"] if a["id"] == made["id"])
    assert (saved["start"], saved["end"], saved["days"]) == ("22:00:00", "06:00:00", [5, 6])
    listed = next(a for a in (await _ask(ws, 2, "alerts"))["result"]["alerts"] if a["id"] == made["id"])
    assert (listed["start"], listed["days"]) == ("22:00:00", [5, 6])
    bo = (await _ask(ws, 3, "alerts"))["result"]["people"][1]
    times = [["22:00", "06:00", [0, 1, 2, 3, 4]], ["22:00", "06:00", [0, 1, 2, 3, 4, 5, 6]], {"start": "13:00", "end": "14:00", "days": [6]}]
    assert (await _ask(ws, 4, "person/save", person_id=bo["id"], changes={"quiet_times": times}))["success"]
    stored = entry.options["people"][bo["id"]]["quiet_times"]
    assert stored == [["13:00:00", "14:00:00", [6]], ["22:00:00", "06:00:00"], ["22:00:00", "06:00:00", [0, 1, 2, 3, 4]]]
    assert (await _ask(ws, 5, "alerts"))["result"]["people"][1]["quiet_times"] == stored
    bad = await _ask(ws, 6, "person/save", person_id=bo["id"], changes={"quiet_times": [["22:00", "06:00", [9]]]})
    assert bad["success"] is False
