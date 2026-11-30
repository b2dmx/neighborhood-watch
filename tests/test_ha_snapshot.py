"""Getting a camera's picture quickly, and having the detector ready for it."""

from __future__ import annotations

import asyncio
from io import BytesIO
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image as Picture

from custom_components.neighborhood_watch.engine import files
from homeassistant.components.camera import Image

from .helpers import _with_detector, watch  # noqa: F401 - watch is a fixture
from .test_ha_integration import trigger

CAMERA = "camera.small"


def _jpeg(width: int) -> bytes:
    out = BytesIO()
    Picture.new("RGB", (width, width // 2), "gray").save(out, "JPEG")
    return out.getvalue()


async def _grab(hass, snapshot, stream):
    """async_snapshot with a stand-in camera: its snapshot and its stream's frame."""
    hass.config.components.add("ffmpeg")
    hass.states.async_set(CAMERA, "idle", {"width": 2560, "height": 1440})

    async def source(_hass, _entity):
        return "rtsp://camera"

    with (
        patch.object(files.camera_component, "async_get_image", snapshot),
        patch.object(files.camera_component, "async_get_stream_source", source),
        # A stand-in for the ffmpeg integration, which needs a video library to import.
        patch.dict(sys.modules, {"homeassistant.components.ffmpeg": SimpleNamespace(async_get_image=stream)}),
    ):
        return await files.async_snapshot(hass, CAMERA)


async def test_a_small_snapshot_is_replaced_by_a_stream_frame_without_waiting_for_it(hass):
    waiting, order = asyncio.Event(), []

    async def quick(*_args, **_kwargs):
        order.append("snapshot")
        return Image("image/jpeg", _jpeg(640))

    async def slow(*_args, **_kwargs):
        order.append("snapshot")
        await waiting.wait()  # never needed once the camera is known to be small
        return Image("image/jpeg", _jpeg(640))

    async def frame(*_args, **_kwargs):
        order.append("stream")
        return b"frame"

    assert await _grab(hass, quick, frame) == b"frame"  # measured: it is small
    async with asyncio.timeout(5):
        assert await _grab(hass, slow, frame) == b"frame"
    assert files.from_stream(hass, CAMERA)


async def test_the_snapshot_still_stands_in_when_the_stream_fails(hass):
    small = _jpeg(640)

    async def snapshot(*_args, **_kwargs):
        return Image("image/jpeg", small)

    async def broken(*_args, **_kwargs):
        raise OSError("no stream")

    for _ in range(2):  # the measuring check, then the both-at-once one
        assert await _grab(hass, snapshot, broken) == small
        assert not files.from_stream(hass, CAMERA)


async def test_both_failing_is_a_failed_picture(hass):
    async def snapshot(*_args, **_kwargs):
        return Image("image/jpeg", _jpeg(640))

    async def broken(*_args, **_kwargs):
        raise OSError("down")

    assert await _grab(hass, snapshot, broken)
    with pytest.raises(OSError):
        await _grab(hass, broken, broken)


async def test_a_full_size_snapshot_never_touches_the_stream(hass):
    async def snapshot(*_args, **_kwargs):
        return Image("image/jpeg", _jpeg(2560))

    async def never(*_args, **_kwargs):
        raise AssertionError("not asked")

    for _ in range(2):
        assert await _grab(hass, snapshot, never) == _jpeg(2560)


async def test_a_check_wakes_the_detector_and_it_stays_awake_in_watch_hours(hass, watch, aioclient_mock, freezer):
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    aioclient_mock.get("http://vision:8765/wake", json={"loaded": False})
    woken = lambda: sum(str(call[1]).endswith("/wake") for call in aioclient_mock.mock_calls)  # noqa: E731
    await trigger(hass, "yard")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert woken() == 1
    engine = watch["entry"].runtime_data
    engine._keep_detector_awake()  # just woken: not again yet
    await hass.async_block_till_done(wait_background_tasks=True)
    assert woken() == 1
    engine._woken -= 600
    engine._keep_detector_awake()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert woken() == 2
    cameras = engine.typical_timing()["cameras"]
    assert cameras["yard"]["from_stream"] is False
