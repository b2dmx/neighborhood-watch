"""The vision service's side of managing Home Assistant: requests wait for Home Assistant."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("nw_home", Path(__file__).parent.parent / "vision" / "home.py")
home = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(home)


async def test_a_request_waits_for_home_assistant_and_gets_its_answer(tmp_path):
    h = home.Home(tmp_path / "home.json")
    assert await h.ask({"kind": "overview"}, "") == {"offline": True}  # nobody is polling
    assert await h.take(0) == []
    asking = asyncio.ensure_future(h.ask({"kind": "overview"}, "pw", within=5))
    [request] = await h.take(5)
    assert (request["body"], request["password"]) == ({"kind": "overview"}, "pw")
    assert h.reply(request["id"], {"overview": 1}) is True
    assert await asking == {"overview": 1}
    assert h.reply(request["id"], {}) is False and h.waiting == []


async def test_an_unanswered_request_gives_up(tmp_path):
    h = home.Home(tmp_path / "home.json")
    await h.take(0)
    assert "didn't answer" in (await h.ask({"kind": "x"}, "", within=0.01))["error"]
    assert h.waiting == [] and h.answers == {}


async def test_only_the_home_assistant_that_polls_may_take_or_answer(tmp_path, monkeypatch):
    h = home.Home(tmp_path / "home.json")
    assert not h.owner("")
    assert h.owner("first")
    await h.take(0)
    assert h.owner("first") and not h.owner("second")
    again = home.Home(tmp_path / "home.json")  # after a restart: still the first one's
    assert again.owner("first") and not again.owner("second")
    h.polled -= home.NEW_OWNER_AFTER + home.CONNECTED_FOR  # gone for a long while
    monkeypatch.setattr(home, "STARTED", home.STARTED - 2 * home.NEW_OWNER_AFTER)
    assert h.owner("second")
