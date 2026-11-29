"""The page's side of managing Home Assistant's Neighborhood Watch settings.

This service has no way into Home Assistant and keeps no sign-in to it. What the page asks
for waits here until Home Assistant (which polls) takes it, does it and posts the answer.
Nothing is stored but the token of the Home Assistant that polls, so another device can't
take the requests or answer them.
"""

from __future__ import annotations

import asyncio
import hmac
import itertools
import json
from pathlib import Path
import time

from aiohttp import web

MAX_WAITING = 20
MAX_WAIT = 25
ANSWER_WITHIN = 35  # seconds the page waits
CONNECTED_FOR = 60  # a poll this recent: Home Assistant is listening
NEW_OWNER_AFTER = 3600  # a different Home Assistant may take over once the first is this quiet


class Home:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.waiting: list[dict] = []
        self.answers: dict[str, asyncio.Future] = {}
        self.polled = 0.0
        self._ids = itertools.count(1)
        self._new = asyncio.Event()
        try:
            self.token = str(json.loads(path.read_text(encoding="utf-8"))["token"])
        except (OSError, ValueError, KeyError, TypeError):
            self.token = ""

    def connected(self) -> bool:
        return time.monotonic() - self.polled < CONNECTED_FOR

    def owner(self, token: str) -> bool:
        """The Home Assistant that polls: the first one to come, until it goes quiet."""
        if not token:
            return False
        if self.token and hmac.compare_digest(token.encode(), self.token.encode()):
            return True
        if self.token and (self.connected() or time.monotonic() - max(self.polled, STARTED) < NEW_OWNER_AFTER):
            return False
        self.token = token
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"token": token}), encoding="utf-8")
        return True

    async def ask(self, body: dict, password: str, within: float = ANSWER_WITHIN) -> dict:
        if not self.connected():
            return {"offline": True}
        if len(self.answers) >= MAX_WAITING:
            return {"error": "Too many requests are waiting. Try again in a moment."}
        rid = f"{next(self._ids)}-{int(time.time())}"
        answer = self.answers[rid] = asyncio.get_running_loop().create_future()
        self.waiting.append({"id": rid, "body": body, "password": password})
        self._new.set()
        try:
            return await asyncio.wait_for(answer, within)
        except TimeoutError:
            return {"error": "Home Assistant didn't answer in time."}
        finally:
            self.answers.pop(rid, None)
            self.waiting = [r for r in self.waiting if r["id"] != rid]

    async def take(self, wait: float) -> list[dict]:
        """What's waiting, waiting a while for something to arrive."""
        self.polled = time.monotonic()
        if not self.waiting:
            self._new.clear()
            try:
                await asyncio.wait_for(self._new.wait(), min(max(wait, 0), MAX_WAIT))
            except TimeoutError:
                pass
        self.polled = time.monotonic()
        taken, self.waiting = self.waiting, []
        return taken

    def reply(self, rid: str, reply: dict) -> bool:
        answer = self.answers.get(rid)
        if answer is None or answer.done():
            return False
        answer.set_result(reply)
        return True


STARTED = time.monotonic()


def routes(home: Home) -> list:
    async def sent(request: web.Request) -> dict | None:
        # Only JSON requests: another site's page can't send one here without being allowed.
        if request.content_type != "application/json":
            return None
        try:
            body = await request.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    async def ask(request: web.Request) -> web.Response:
        body = await sent(request)
        if body is None or not isinstance(body.get("body"), dict):
            return web.json_response({"error": "bad request"}, status=400)
        return web.json_response(await home.ask(body["body"], str(body.get("password") or "")))

    async def requests(request: web.Request) -> web.Response:
        if not home.owner(request.headers.get("X-Home-Token", "")):
            return web.json_response({"error": "another Home Assistant is connected"}, status=403)
        try:
            wait = float(request.query.get("wait", 0))
        except ValueError:
            wait = 0
        return web.json_response({"requests": await home.take(wait)})

    async def replies(request: web.Request) -> web.Response:
        if not home.owner(request.headers.get("X-Home-Token", "")):
            return web.json_response({"error": "another Home Assistant is connected"}, status=403)
        body = await sent(request)
        if body is None or not isinstance(body.get("reply"), dict):
            return web.json_response({"error": "bad request"}, status=400)
        return web.json_response({"taken": home.reply(str(body.get("id")), body["reply"])})

    return [web.post("/home/ask", ask), web.get("/home/requests", requests), web.post("/home/replies", replies)]
