"""NAS AI: an AI model of our own, so a local model that can see (run next to the vision
service) is picked in First look and Second opinion like any other model.

The prompt and photos go to the vision service (POST /ask), which asks the local model.
Home Assistant needs no key and no other integration. It appears only when the vision
service's address is set and that service has a local model (NW_LLM_URL)."""
from __future__ import annotations

import asyncio
import base64

from homeassistant.components import ai_task
from homeassistant.components.conversation import ChatLog
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import WatchConfigEntry
from .const import AI_TIMEOUT, DOMAIN
from .engine import WatchEngine
from .entity import WatchEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WatchConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    watch = entry.runtime_data
    if not watch.detector_url:
        return
    # Only when the vision service has a local model set up (or it had one before: the
    # service may just be away while Home Assistant starts).
    known = er.async_get(hass).async_get_entity_id("ai_task", DOMAIN, f"{entry.entry_id}_hub_nas_ai")
    configured = False
    if not known:
        try:
            async with asyncio.timeout(5):
                response = await async_get_clientsession(hass).get(f"{watch.detector_url}/llm")
                configured = bool((await response.json(content_type=None)).get("configured"))
        except Exception:  # noqa: BLE001 - no vision service, or an older one: no local model
            configured = False
    if known or configured:
        async_add_entities([NasAI(watch)])


class NasAI(WatchEntity, ai_task.AITaskEntity):
    _attr_supported_features = ai_task.AITaskEntityFeature.GENERATE_DATA | ai_task.AITaskEntityFeature.SUPPORT_ATTACHMENTS

    def __init__(self, watch: WatchEngine) -> None:
        WatchEntity.__init__(self, watch, "nas_ai")

    async def _async_generate_data(
        self, task: ai_task.GenDataTask, chat_log: ChatLog
    ) -> ai_task.GenDataTaskResult:
        images = []
        for attachment in task.attachments or []:
            images.append(base64.b64encode(await self.hass.async_add_executor_job(attachment.path.read_bytes)).decode())
        try:
            async with asyncio.timeout(AI_TIMEOUT):
                response = await async_get_clientsession(self.hass).post(
                    f"{self.watch.detector_url}/ask", json={"prompt": task.instructions, "images": images}
                )
                body = await response.json(content_type=None)
        except (TimeoutError, OSError, ValueError) as err:
            raise HomeAssistantError(f"The NAS AI did not answer: {type(err).__name__}") from err
        except Exception as err:  # noqa: BLE001 - aiohttp errors: no answer, the next model is tried
            raise HomeAssistantError(f"The NAS AI did not answer: {type(err).__name__}") from err
        if response.status != 200 or not isinstance(body, dict) or not str(body.get("text") or "").strip():
            raise HomeAssistantError(f"The NAS AI gave no answer: {str((body.get('error') if isinstance(body, dict) else None) or response.status)[:150]}")
        return ai_task.GenDataTaskResult(conversation_id=chat_log.conversation_id, data=str(body["text"]).strip())
