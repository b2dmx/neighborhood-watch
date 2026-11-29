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
    # The critical-alerts switches the page shows as toggles.
    assert result["cameras"][0]["critical"] == "switch.garage_critical_alerts_for_anything_here"
    assert result["animals"][0]["critical"] == "switch.luna_critical_alerts"
    assert result["catch_all_critical"]["pest"] == "switch.neighborhood_watch_pests_critical_alerts"
    assert result["catch_all_critical"]["motion"] == "switch.neighborhood_watch_unsure_motion_critical_alerts"
    assert result["second_opinion"] is True and result["animals"][0]["needs_second_opinion"] is True  # priority


async def test_panel_roster_has_the_page_switches_and_a_reload_marker(hass, watch, hass_ws_client):
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "neighborhood_watch/roster"})
    result = (await ws.receive_json())["result"]
    assert result["dataset"] is True  # saving checked photos is on unless turned off
    luna = result["animals"][0]
    assert luna["alerts"] == "switch.luna_alerts" and luna["missing"] == "switch.luna_missing_mode"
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
    assert len(paths) >= 7
    assert '["alerts_menu", kind, pick] : [kind, pick]' in script  # a person's and a camera's pages
    entry = watch["entry"]
    for path in [*paths, ["alerts_menu", "people"], ["cameras"]]:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        for step in path:
            result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})
        assert result["type"] is FlowResultType.FORM, path
        hass.config_entries.options.async_abort(result["flow_id"])
