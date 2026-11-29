"""Bulk scans of saved footage."""

from __future__ import annotations

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.neighborhood_watch.const import DOMAIN
from .test_ha_integration import FIRST, SECOND
from .helpers import _jpeg, kinds, state, watch  # noqa: F401 - watch is a fixture


async def test_bulk_scan_names_visits_and_writes_report(hass, watch, aioclient_mock):
    entry = watch["entry"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "detector_url": "http://vision:8765"})
    await hass.async_block_till_done()
    aioclient_mock.post("http://vision:8765/scan", json={"id": "s1"})
    aioclient_mock.get(
        "http://vision:8765/scan/s1",
        json={
            "state": "done",
            "files_total": 3,
            "files_done": 3,
            "visits": [
                {"n": 1, "file": "a.jpg", "kind": "image", "start": 0, "end": 0, "confidence": 0.8},
                {"n": 2, "file": "clip.mp4", "kind": "video", "start": 4, "end": 9, "confidence": 0.6},
            ],
        },
    )
    aioclient_mock.get("http://vision:8765/scan/s1/frame/1", content=_jpeg())
    aioclient_mock.get("http://vision:8765/scan/s1/frame/2", content=_jpeg())
    aioclient_mock.post("http://vision:8765/scan/s1/report", json={"report": "trail/neighborhood-watch-report"})
    watch["ai"].say(FIRST, "Raccoon|high|na|na|", "Unknown Cat|medium|striped|grey|big tabby")
    watch["ai"].say(SECOND, "Raccoon|high|na|na|", "Unknown Cat|medium|striped|grey|big tabby")

    result = await hass.services.async_call(DOMAIN, "scan", {"folder": "trail"}, blocking=True, return_response=True)
    assert result == {"scan_id": "s1"}
    await hass.async_block_till_done(wait_background_tasks=True)

    last = state(hass, "sensor.neighborhood_watch_last_scan")
    assert last.state == "2 visits"
    assert last.attributes["tally"] == {"Raccoon": 1, "Unknown Cat": 1}
    assert last.attributes["report"] == "trail/neighborhood-watch-report"
    report_call = next(c for c in aioclient_mock.mock_calls if str(c[1]).endswith("/report"))
    assert report_call[2]["names"]["1"]["animal"] == "Raccoon"
    # Old footage never moves tracking, but the visits wait for review.
    assert "Raccoon" not in kinds(hass)
    assert state(hass, "sensor.neighborhood_watch_to_review").state == "2"
    assert any(m["title"] == "Scan finished — trail" for m in watch["sent"])


async def test_scan_needs_a_detector(hass, watch):
    from homeassistant.exceptions import ServiceValidationError

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "scan", {"folder": "x"}, blocking=True, return_response=True)
    assert err.value.translation_key == "no_detector"


async def test_scan_with_the_detector_down_is_a_friendly_error(hass, watch, aioclient_mock):
    import aiohttp

    from homeassistant.exceptions import ServiceValidationError

    entry = watch["entry"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "detector_url": "http://vision:8765"})
    await hass.async_block_till_done()
    aioclient_mock.post("http://vision:8765/scan", exc=aiohttp.ClientError("down"))
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "scan", {"folder": "x"}, blocking=True, return_response=True)
    # A failure on the detector's side, not a mistake in the call.
    assert not isinstance(err.value, ServiceValidationError)
    assert err.value.translation_key == "scan_failed"
