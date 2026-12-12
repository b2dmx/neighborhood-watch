"""A local language model that can see (any OpenAI-style server) used as an AI model.

The vision service calls it so Home Assistant needs no key and no extra integration: HA
sends the prompt and photos to POST /ask here, and this module asks the model.

Off until NW_LLM_URL is set (e.g. http://host.docker.internal:11500/v1, for which the container
needs extra_hosts: ["host.docker.internal:host-gateway"]): anyone who can reach this service
can then ask the model through it. NW_LLM_MODEL (default "nas"),
NW_LLM_KEY (only if the server wants one), NW_LLM_TIMEOUT (seconds, default 90).

trial() asks the model about photos you already answered and counts how often it agrees,
so it is judged before anyone relies on it.
"""
from __future__ import annotations

import asyncio
import base64
import json
from io import BytesIO
import os
import random
import time

from aiohttp import ClientError, ClientSession, ClientTimeout
from PIL import Image

URL = os.environ.get("NW_LLM_URL", "").strip().rstrip("/")
MODEL = os.environ.get("NW_LLM_MODEL", "nas").strip() or "nas"
KEY = os.environ.get("NW_LLM_KEY", "").strip()
TIMEOUT = float(os.environ.get("NW_LLM_TIMEOUT", "90"))
MAX_SIDE = 1024  # a photo is shrunk to this before it is sent: smaller is faster and enough to see an animal


class LLMError(Exception):
    """The model could not be asked, or sent nothing back."""


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {KEY}"} if KEY else {}


def shrink(data: bytes) -> bytes:
    """The photo as a JPEG no larger than MAX_SIDE on its long side."""
    with Image.open(BytesIO(data)) as img:
        img = img.convert("RGB")
        img.thumbnail((MAX_SIDE, MAX_SIDE))
        out = BytesIO()
        img.save(out, "JPEG", quality=88)
        return out.getvalue()


async def ask(prompt: str, images: list[bytes]) -> str:
    """The model's reply to the prompt about these photos (JPEG or PNG bytes)."""
    if not URL:
        raise LLMError("no local model is set up (NW_LLM_URL)")
    content: list[dict] = [{"type": "text", "text": prompt}]
    loop = asyncio.get_running_loop()
    for data in images:
        # Off the event loop: shrinking a photo must not hold up detection.
        encoded = base64.b64encode(await loop.run_in_executor(None, shrink, data)).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}})
    body = {"model": MODEL, "messages": [{"role": "user", "content": content}], "temperature": 0, "max_tokens": 600}
    try:
        async with ClientSession(timeout=ClientTimeout(total=TIMEOUT), headers=_headers()) as http:
            async with http.post(f"{URL}/chat/completions", json=body) as response:
                raw = await response.text()
                try:
                    payload = json.loads(raw)
                except ValueError:  # a plain-text refusal (a device that isn't allowed, a proxy's error page)
                    payload = raw
                if response.status != 200:
                    detail = payload.get("error") if isinstance(payload, dict) else payload
                    raise LLMError(f"the model answered {response.status}: {str(detail)[:200]}")
    except (ClientError, TimeoutError, OSError) as err:
        raise LLMError(f"could not reach the model: {type(err).__name__} {err}"[:240]) from err
    try:
        text = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as err:
        raise LLMError("the model's reply had no text") from err
    if not isinstance(text, str) or not text.strip():
        raise LLMError("the model's reply had no text")
    return text.strip()


async def ping() -> dict:
    """Is the model reachable, and does it list the configured model?"""
    if not URL:
        return {"ok": False, "configured": False, "model": MODEL}
    started = time.monotonic()
    try:
        async with ClientSession(timeout=ClientTimeout(total=10), headers=_headers()) as http:
            async with http.get(f"{URL}/models") as response:
                ok = response.status == 200
                payload = await response.json(content_type=None) if ok else {}
                status = response.status
    except (ClientError, TimeoutError, OSError) as err:
        return {"ok": False, "configured": True, "model": MODEL, "error": f"{type(err).__name__}"}
    names = [m.get("id") for m in (payload.get("data") or []) if isinstance(m, dict)] if isinstance(payload, dict) else []
    return {
        "ok": ok,
        "configured": True,
        "model": MODEL,
        "listed": MODEL in names if names else None,
        "status": status,
        "ms": round((time.monotonic() - started) * 1000),
    }


def question(names: list[str]) -> str:
    return (
        "This is a photo from a home security camera. Is there an animal in it? "
        f"If so, which one of these is it: {', '.join(names)}? If it is an animal that is none of these, "
        "answer Other animal. If there is no animal (only a person, a car, shadows, plants or nothing), "
        "answer Nothing. Reply with only the name."
    )


def agrees(reply: str, truth: str, names: list[str]) -> bool:
    """Does the reply name the animal (or Nothing) that the photo was answered with?"""
    text = reply.strip().lower().rstrip(".!")
    truth = truth.strip().lower()
    if truth in ("", "nothing", "none"):
        return text.startswith(("nothing", "none", "no animal"))
    if truth in (n.lower() for n in names):
        return truth in text and not text.startswith(("nothing", "none"))
    return text.startswith("other")  # an animal that isn't among the names


async def trial(samples: list, names: list[str], count: int, state: dict) -> None:
    """Ask about `count` answered photos (half animals, half empty) and keep the score in state."""
    rng = random.Random(7)
    animals = [s for s in samples if s.animal and s.trust == "confirmed"]
    empties = [s for s in samples if not s.animal and s.trust == "confirmed" and s.answered_kind is None]
    rng.shuffle(animals)
    rng.shuffle(empties)
    picked = animals[: count // 2 + count % 2] + empties[: count // 2]
    rng.shuffle(picked)
    state.update(state="running", asked=0, total=len(picked), agreed=0, failed=0, seconds=[], misses=[], by={})
    prompt = question(names)
    for sample in picked:
        if state.get("stop"):
            break
        truth = sample.name if sample.animal else "Nothing"
        kind = truth if truth.lower() in (n.lower() for n in names) or truth == "Nothing" else "Other animal"
        started = time.monotonic()
        try:
            reply = await ask(prompt, [sample.jpg.read_bytes()])
        except (LLMError, OSError, ValueError) as err:
            state["failed"] += 1
            state["last_error"] = str(err)
            continue
        state["seconds"].append(round(time.monotonic() - started, 1))
        state["asked"] += 1
        right = agrees(reply, truth, names)
        by = state["by"].setdefault(kind, {"asked": 0, "agreed": 0})
        by["asked"] += 1
        by["agreed"] += int(right)
        if right:
            state["agreed"] += 1
        elif len(state["misses"]) < 20:
            state["misses"].append({"id": sample.id, "answered": truth, "model_said": reply[:80]})
    secs = sorted(state["seconds"])
    state.update(state="done", typical_seconds=secs[len(secs) // 2] if secs else None)
