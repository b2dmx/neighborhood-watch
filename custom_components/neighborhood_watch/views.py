"""HTTP view: the saved photo of one sighting, for the card's review list.

Authenticated; the card asks Home Assistant to sign the path so a plain <img> can load it.
"""
from __future__ import annotations

import time

from aiohttp import web

try:  # Home Assistant 2026.10 replaced voluptuous with probatio (same API).
    import probatio as vol
except ImportError:  # pragma: no cover - older Home Assistant
    import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.http import KEY_HASS

from .const import DOMAIN
from .engine import WatchEngine


def _watch(hass: HomeAssistant) -> WatchEngine | None:
    return next(
        (
            e.runtime_data
            for e in hass.config_entries.async_loaded_entries(DOMAIN)
            if isinstance(getattr(e, "runtime_data", None), WatchEngine)
        ),
        None,
    )


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/activity", vol.Optional("days", default=7): vol.All(int, vol.Range(min=1, max=30))}
)
@callback
def ws_activity(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """The card's Activity section (any signed-in user, like the photos themselves)."""
    watch = _watch(hass)
    connection.send_result(msg["id"], {"visits": watch.activity(msg["days"]) if watch else []})


class FrameView(HomeAssistantView):
    url = "/api/neighborhood_watch/frame/{sid}"
    extra_urls = ["/api/neighborhood_watch/frame/{sid}/{variant}"]
    name = "api:neighborhood_watch:frame"
    requires_auth = True

    async def get(self, request: web.Request, sid: str, variant: str = "") -> web.Response:
        if not sid.isalnum() or len(sid) > 32:
            return web.Response(status=400)
        hass = request.app[KEY_HASS]
        watch = _watch(hass)
        if watch is None:
            return web.Response(status=503, headers={"Retry-After": "5"})
        day = watch.photo_day(sid)
        if not day:
            return web.Response(status=404)
        started = time.monotonic()
        frame = await watch.async_picture(day, sid, variant, request.query.get("v", ""))
        if frame is None:
            return web.Response(status=404)
        return web.Response(
            body=frame,
            content_type="image/jpeg",
            # How long it took to get (visible in a browser's network tools).
            headers={
                "Cache-Control": "private, max-age=86400",
                "Server-Timing": f"picture;dur={(time.monotonic() - started) * 1000:.0f}",
            },
        )
