"""Times, snapshots and the photo files."""
from __future__ import annotations

import logging
import asyncio
from datetime import datetime
from pathlib import Path
import time
from typing import Any

from homeassistant.components import camera as camera_component
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, MEDIA_SUBDIR, SNAPSHOT_TIMEOUT

_LOGGER = logging.getLogger(__package__)

STREAM_FRAME_PIXELS = 3_100_000  # a frame taken from the stream is scaled down to about this many pixels (a 180° panorama keeps its height)
SNAPSHOT_RECHECK_SECONDS = 3600  # how often a camera's snapshot size is measured again
_FROM_STREAM = f"{DOMAIN}_from_stream"
_SNAPSHOT_SMALL = f"{DOMAIN}_snapshot_small"  # hass.data: {entity_id: (small, measured at)}

def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None

def _row_time(row: dict[str, Any]) -> str:
    """A sighting's sort key: its UTC ISO time ("" sorts a row without one first)."""
    return row.get("time") or ""

def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = dt_util.parse_datetime(str(value))
    if parsed and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed

def _local_dt(value: Any) -> datetime | None:
    """A date-time picker value (local, no zone) or an ISO string, as UTC."""
    if not value:
        return None
    parsed = dt_util.parse_datetime(str(value))
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(parsed)

def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(content)
    tmp.replace(path)

def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None

def _image_width(content: bytes) -> int:
    from io import BytesIO

    from PIL import Image

    try:
        with Image.open(BytesIO(content)) as img:
            return img.width
    except Exception:  # noqa: BLE001
        return 0

async def async_snapshot(hass: HomeAssistant, entity_id: str) -> bytes:
    """A camera's snapshot at full resolution.

    Some cameras hand Home Assistant a small snapshot (older UniFi Protect cameras give
    640x360) although their stream is 2K or 4K. When the snapshot is well below the
    stream's size, one frame is taken from the stream instead (about 3 MP at most); if that
    fails, the snapshot is used as it is. Whether a camera's snapshot is small is measured
    once an hour, not on every check. For a camera already known to be small, both are asked
    for at once, so a check never waits for them one after the other.
    """

    def snapshot():
        return camera_component.async_get_image(hass, entity_id, timeout=SNAPSHOT_TIMEOUT)

    hass.data.setdefault(_FROM_STREAM, {})[entity_id] = False
    state = hass.states.get(entity_id)
    want = (state.attributes.get("width") if state else None) or 0
    if not isinstance(want, int) or want <= 0 or "ffmpeg" not in hass.config.components:
        return (await snapshot()).content
    known: dict[str, tuple[bool, float]] = hass.data.setdefault(_SNAPSHOT_SMALL, {})
    small, measured = known.get(entity_id, (False, 0.0))
    if not measured or time.monotonic() - measured > SNAPSHOT_RECHECK_SECONDS:
        image = await snapshot()
        small = await hass.async_add_executor_job(_image_width, image.content) < want * 0.6
        known[entity_id] = (small, time.monotonic())
        if not small:
            return image.content
        return await _stream_frame(hass, entity_id, state, want) or image.content
    if not small:
        return (await snapshot()).content
    spare = hass.async_create_background_task(snapshot(), f"{DOMAIN} spare snapshot {entity_id}")
    # Its failure only matters when the stream fails too (then it is raised below).
    spare.add_done_callback(lambda task: task.cancelled() or task.exception())
    try:
        if frame := await _stream_frame(hass, entity_id, state, want):
            spare.cancel()
            return frame
        return (await spare).content
    except asyncio.CancelledError:
        spare.cancel()
        raise


async def _stream_frame(hass: HomeAssistant, entity_id: str, state: State, want: int) -> bytes | None:
    """One frame from the camera's stream, at most about 3 MP; None if it can't be had."""
    size: dict[str, int] = {}
    high = state.attributes.get("height")
    if isinstance(high, int) and high > 0 and want * high > STREAM_FRAME_PIXELS:
        # ffmpeg's -s needs both sides: keep the stream's shape (even sizes for the encoder).
        k = (STREAM_FRAME_PIXELS / (want * high)) ** 0.5
        size = {"width": round(want * k / 2) * 2, "height": round(high * k / 2) * 2}
    try:
        from homeassistant.components.ffmpeg import async_get_image as ffmpeg_image

        source = await camera_component.async_get_stream_source(hass, entity_id)
        if source:
            async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                frame = await ffmpeg_image(hass, source, **size)
            if frame:
                hass.data[_FROM_STREAM][entity_id] = True
                return frame
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("%s: stream frame failed, using the snapshot: %s", entity_id, err)
    return None


def from_stream(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether the last picture of this camera was a frame of its stream."""
    return bool(hass.data.get(_FROM_STREAM, {}).get(entity_id))


def _write_frames(frame: Path, notification: Path, content: bytes) -> OSError | None:
    """The frame the AI reads (must be written) and the notification copy (best-effort:
    its error is returned)."""
    _write(frame, content)
    try:
        _write(notification, content)
    except OSError as err:
        return err
    return None

def _already_noted(note: str, existing: str | None) -> bool:
    """A note the AI is already given (a repeated tap of an alert's button) isn't added again."""
    return note.casefold() in (existing or "").casefold()

def _rotate_and_write(path: Path, content: bytes) -> None:
    """Keep the previous photo so a wrong identification can be undone."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.replace(path.with_name(path.stem + ".prev" + path.suffix))
    _write(path, content)

def _restore_previous(path: Path) -> bool:
    prev = path.with_name(path.stem + ".prev" + path.suffix)
    if prev.exists():
        prev.replace(path)
        return True
    path.unlink(missing_ok=True)
    return False

def media_root(hass: HomeAssistant) -> tuple[str, Path]:
    """The media folder the AI reads attachments from, and our folder inside it."""
    media_dirs = hass.config.media_dirs or {"local": hass.config.path("media")}
    key = "local" if "local" in media_dirs else next(iter(media_dirs))
    return key, Path(media_dirs[key]) / MEDIA_SUBDIR

def reference_file(hass: HomeAssistant, animal_slug: str) -> Path:
    return media_root(hass)[1] / "reference" / f"{animal_slug}.jpg"

def save_reference(source: Path | bytes, target: Path, max_side: int = 1280) -> None:
    """Store a reference photo as a JPEG no larger than `max_side` (fewer AI tokens)."""
    from io import BytesIO  # noqa: PLC0415

    from PIL import Image  # noqa: PLC0415

    try:  # iPhone photos (HEIC/HEIF)
        from pillow_heif import register_heif_opener  # noqa: PLC0415

        register_heif_opener()
    except ImportError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(BytesIO(source) if isinstance(source, bytes) else source) as original:
        img = original.convert("RGB")
        img.thumbnail((max_side, max_side))
        buffer = BytesIO()
        img.save(buffer, "JPEG", quality=90)
    _write(target, buffer.getvalue())

def remove_file(path: Path) -> None:
    path.unlink(missing_ok=True)
