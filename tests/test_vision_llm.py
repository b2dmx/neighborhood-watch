"""The local model client of the vision service (vision/llm.py), against a fake OpenAI-style server."""

from __future__ import annotations

from io import BytesIO
import importlib.util
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
import pytest

_spec = importlib.util.spec_from_file_location("nw_llm", Path(__file__).parent.parent / "vision" / "llm.py")
llm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(llm)


def _jpeg(size=(2000, 1000)) -> bytes:
    out = BytesIO()
    Image.new("RGB", size, "gray").save(out, "JPEG")
    return out.getvalue()


async def _server(replies, seen):
    async def chat(request):
        body = await request.json()
        seen.append(body)
        reply = replies.pop(0) if replies else "Nothing"
        if isinstance(reply, int):
            return web.json_response({"error": "boom"}, status=reply)
        return web.json_response({"choices": [{"message": {"content": reply}}]})

    async def models(_request):
        return web.json_response({"data": [{"id": "nas"}]})

    app = web.Application()
    app.add_routes([web.post("/v1/chat/completions", chat), web.get("/v1/models", models)])
    server = TestServer(app)
    await server.start_server()
    return server


async def test_a_photo_is_shrunk_and_sent_with_the_prompt(monkeypatch, socket_enabled):
    seen: list = []
    server = await _server(["  Milo \n"], seen)
    monkeypatch.setattr(llm, "URL", str(server.make_url("/v1")))
    try:
        assert await llm.ask("Who?", [_jpeg()]) == "Milo"
        assert (await llm.ping())["ok"] is True
    finally:
        await server.close()
    parts = seen[0]["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "Who?"}
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert seen[0]["model"] == "nas" and seen[0]["temperature"] == 0


async def test_a_model_that_errors_or_is_down_raises_one_plain_error(monkeypatch, socket_enabled):
    seen: list = []
    server = await _server([500], seen)
    monkeypatch.setattr(llm, "URL", str(server.make_url("/v1")))
    try:
        with pytest.raises(llm.LLMError, match="500"):
            await llm.ask("Who?", [_jpeg()])
    finally:
        await server.close()
    monkeypatch.setattr(llm, "URL", "http://127.0.0.1:9/v1")
    with pytest.raises(llm.LLMError, match="could not reach"):
        await llm.ask("Who?", [_jpeg()])
    assert (await llm.ping())["ok"] is False


def test_shrink_keeps_the_long_side_within_the_limit():
    out = Image.open(BytesIO(llm.shrink(_jpeg())))
    assert max(out.size) == llm.MAX_SIDE


def test_what_counts_as_agreeing():
    names = ["Milo", "Luna"]
    assert llm.agrees("Milo.", "Milo", names)
    assert not llm.agrees("Luna", "Milo", names)
    assert llm.agrees("Nothing", "Nothing", names) and llm.agrees("No animal in the photo", "Nothing", names)
    assert not llm.agrees("Milo", "Nothing", names)
    assert not llm.agrees("Nothing", "Milo", names)
    assert llm.agrees("Other animal", "Raccoon", names) and not llm.agrees("Milo", "Raccoon", names)


async def test_the_trial_scores_the_model_on_answered_photos(monkeypatch, tmp_path, socket_enabled):
    seen: list = []
    jpg = tmp_path / "a.jpg"
    jpg.write_bytes(_jpeg((200, 100)))

    def sample(sid, animal, name):
        return SimpleNamespace(id=sid, jpg=jpg, animal=animal, name=name, trust="confirmed", answered_kind=None)

    samples = [sample("1", True, "Milo"), sample("2", True, "Milo"), sample("3", False, ""), sample("4", False, "")]
    server = await _server(["Milo", "Luna", "Nothing", "Nothing"], seen)
    monkeypatch.setattr(llm, "URL", str(server.make_url("/v1")))
    state: dict = {}
    try:
        await llm.trial(samples, ["Milo", "Luna"], 4, state)
    finally:
        await server.close()
    assert state["state"] == "done" and state["asked"] == 4 and state["failed"] == 0
    assert state["agreed"] + len(state["misses"]) == 4
    assert set(state["by"]) == {"Milo", "Nothing"}


async def test_it_is_off_until_an_address_is_set(monkeypatch):
    monkeypatch.setattr(llm, "URL", "")
    assert (await llm.ping()) == {"ok": False, "configured": False, "model": "nas"}
    with pytest.raises(llm.LLMError, match="set up"):
        await llm.ask("Who?", [_jpeg()])


async def test_a_plain_text_refusal_is_one_plain_error(monkeypatch, socket_enabled):
    async def refuse(_request):
        return web.Response(status=403, text="This device is not on the allowed list.")

    app = web.Application()
    app.router.add_post("/v1/chat/completions", refuse)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setattr(llm, "URL", f"http://127.0.0.1:{port}/v1")
    try:
        with pytest.raises(llm.LLMError, match="403.*allowed list"):
            await llm.ask("what is it", [])
    finally:
        await runner.cleanup()
