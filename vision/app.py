"""Neighborhood Watch vision service: an animal detector on OpenVINO (MegaDetector v6, or
a model trained on the owner's labelled photos by train.py).

POST /detect  (body: a JPEG/PNG)  ->  {"width", "height", "ms", "device",
                                        "detections": [{"label", "confidence", "box": [x1, y1, x2, y2]}]}
GET  /health  ->  {"ok": true, "device": ..., "model": ..., "trained": ...}
POST /scan    {"path": "<folder under NW_SCAN_ROOT>"}  ->  {"id"}      (bulk scan, runs in the background)
GET  /scan/<id>                ->  progress and visits
GET  /scan/<id>/frame/<n>      ->  a visit's best frame (JPEG)
POST /scan/<id>/report {"names": {"<n>": {"animal", "confidence"}}}  ->  writes the report into the folder
POST /train   ->  starts a training round now (409 if one is running)
GET  /train   ->  training status and the last round's results
POST /train/stop     ->  stops the round that is running (it is recorded as stopped, never promoted)
GET  /boxes           ->  answered animal photos that need a box before training can use them
POST /ask  {"prompt", "images": [base64]}  ->  {"text", "ms"}  (a local model that can see; llm.py)
GET  /llm             ->  is that model reachable;  POST /llm/trial {"n"} scores it on answered photos, GET /llm/trial shows the score
POST /train/undo     ->  serves the model from before the last promoted round again
GET  /train/history  ->  every round's results (without the photo id lists)
POST /groups  ->  looks for repeat visitors among unknown animals (groups.py); GET /groups -> the result
GET  /settings       ->  the detector and training settings; POST /settings {...} changes some of them
GET  /               ->  a web page with all of the above

Boxes are in pixels of the image that was sent. Labels: animal, person, vehicle (a trained
model only has animal). Runs on an Intel GPU/NPU when the container can see /dev/dri,
otherwise on the CPU.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from io import BytesIO
import json
import os
from pathlib import Path
import pickle
import shutil
import signal
import subprocess
import sys
import threading
import time

from aiohttp import web
from PIL import Image, UnidentifiedImageError


VERSION = "0.45.10"  # shown in the page's credits; a test keeps it the same as the integration's
MODEL_DIR = Path(os.environ.get("NW_MODEL", "/models/megadetector"))
DECODE_PIXELS = 3_100_000  # decode no bigger than about this: enough detail for the tiles
SCAN_ROOT = Path(os.environ.get("NW_SCAN_ROOT", "/scan"))
WORK = Path(os.environ.get("NW_WORK", "/work"))
DATASET = Path(os.environ.get("NW_DATASET", "/dataset"))
SCANS: dict = {}
KEEP_SCANS = 20  # finished scans (and their frames in WORK) kept; older ones are deleted

# Training (train.py) on the labelled photos in NW_DATASET. The environment gives the
# defaults (NW_TRAIN=0 turns it off); changes made on the web page or through POST /settings
# are kept in WORK/settings.json and win over them.
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
# When a round runs: on the chosen days from the chosen hour, or as soon as enough new photos
# are answered (min_new either way: on schedule, a day without that many is skipped).
_WHEN = ["schedule", "count"]
COUNT_EVERY = 600  # seconds between counts of the answered photos, in "count" mode
_DEVICES = ["auto", "cpu"]  # auto: the Intel GPU when it can be used, otherwise the CPU
# Training length: epochs and early-stop patience (normal: the environment's, 20 and 8).
_LENGTHS = {"quick": (10, 4), "normal": None, "thorough": (40, 15)}
_SIZES = [640, 960, 1280]  # training picture size; the export (and so the detector) uses it too


def _day_name(value: str) -> str:
    v = str(value).strip().lower()
    if v.isdigit():
        return _DAYS[int(v) % 7]
    return next((d for d in _DAYS if v and d.startswith(v[:3])), "sunday")


DEFAULTS = {
    "train_enabled": os.environ.get("NW_TRAIN", "1").strip().lower() not in ("0", "false", "no", "off"),
    "train_day": _day_name(os.environ.get("NW_TRAIN_DAY", "sunday")),
    "train_days": None,  # None: just train_day (settings from before several days could be picked)
    "train_when": "count" if os.environ.get("NW_TRAIN_WHEN", "").strip().lower() == "count" else "schedule",
    "train_hour": int(os.environ.get("NW_TRAIN_HOUR", "13")) % 24,
    "train_device": "cpu" if os.environ.get("NW_TRAIN_DEVICE", "").strip().lower() == "cpu" else "auto",
    "min_new": int(os.environ.get("NW_TRAIN_MIN_NEW", "100")),
    "min_first": int(os.environ.get("NW_TRAIN_MIN_FIRST", "40")),
    "train_length": "normal",
    "train_imgsz": int(os.environ.get("NW_TRAIN_IMGSZ", "960")),
    "detect_device": "cpu" if os.environ.get("NW_DEVICE", "").strip().upper() == "CPU" else "auto",
}
STOP_GRACE = 20  # seconds a stopped round gets to tidy up before it is killed
TRAIN_DIR = WORK / "train"
# The Photos tool: the saved photos (read-only here), their small copies and the inbox of
# boxes and names that Home Assistant has yet to apply.
import photos  # noqa: E402 - needs DATASET and WORK above

PHOTOS = photos.Photos(DATASET, WORK / "thumbs")
INBOX = photos.Inbox(WORK / "inbox.json")
CURRENT = WORK / "models" / "current.txt"
SETTINGS_FILE = WORK / "settings.json"
UI_DIR = Path(__file__).parent

# Memory: OpenVINO, the GPU driver and the compiled model (~500 MB together) live in a
# separate detector process (worker.py), started on the first request and stopped after
# NW_IDLE_UNLOAD seconds without one (0 = keep it), so an idle service holds no GPU at all.
# Starting it again takes a second or two (compiled GPU kernels are cached in WORK).
IDLE_UNLOAD = float(os.environ.get("NW_IDLE_UNLOAD", "600"))


class DetectorProcess:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.info: dict = {}  # from the last process started: name, size, labels, device...
        self.last_used = 0.0
        self.gpu_error = ""  # why the running process left the GPU for the CPU, if it did
        self.last: dict = {}  # how the last real detection went: {"ok", "at"[, "error"]}

    @property
    def loaded(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _ask(self, op: str, payload=None):
        pickle.dump((op, payload), self.proc.stdin, protocol=pickle.HIGHEST_PROTOCOL)
        self.proc.stdin.flush()
        reply = pickle.load(self.proc.stdout)
        if isinstance(reply, dict) and "error" in reply:
            raise RuntimeError(reply["error"])
        return reply

    def _start(self) -> None:
        self.proc = subprocess.Popen(  # noqa: S603
            [sys.executable, str(Path(__file__).with_name("worker.py"))],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env={**os.environ, "NW_DEVICE": detect_device()},
        )
        try:
            self.info = self._ask("info")
            self.gpu_error = ""
        except Exception:
            self._stop()
            raise

    def _stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
            proc.wait(10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()

    def detect(self, img: Image.Image) -> list[dict]:
        payload = (img.width, img.height, img.convert("RGB").tobytes())
        with self.lock:
            self.last_used = time.monotonic()
            for attempt in (1, 2):  # a process that died (or was stopped) is started again once
                if not self.loaded:
                    self._stop()
                    self._start()
                try:
                    return self._found(self._ask("detect", payload))
                except (EOFError, OSError, pickle.UnpicklingError):
                    self._stop()
                    if attempt == 2:
                        raise
                finally:
                    self.last_used = time.monotonic()
        return []

    def _found(self, reply) -> list[dict]:
        """The detections in a worker's reply; it also says which device really answered."""
        if not isinstance(reply, dict):  # an older worker
            return reply
        self.info = {**self.info, "device": reply.get("device") or self.info.get("device")}
        self.gpu_error = reply.get("gpu_error") or ""
        return reply.get("found", [])

    def refresh(self) -> None:
        """Stop the process and read the served model's details again (after a model switch
        or a change of Detects with: the next request starts it on the chosen device)."""
        with self.lock:
            self._stop()
            self._start()
            self._stop()

    def wake(self) -> None:
        """Load the model now, ahead of the photo that needs it."""
        with self.lock:
            self.last_used = time.monotonic()
            if not self.loaded:
                self._stop()
                self._start()
                self._found(self._ask("detect", (32, 32, bytes(32 * 32 * 3))))  # the first run compiles it
                self.last_used = time.monotonic()

    def stop_if_idle(self, idle: float) -> bool:
        with self.lock:
            if self.loaded and time.monotonic() - self.last_used > idle:
                self._stop()
                return True
        return False


def detect_device() -> str:
    """NW_DEVICE for the detector process: the CPU when Detects with is CPU, otherwise the
    environment's choice (AUTO: the Intel GPU when there is one)."""
    if settings()["detect_device"] == "cpu":
        return "CPU"
    wanted = os.environ.get("NW_DEVICE", "AUTO").strip().upper()
    return "AUTO" if wanted in ("", "CPU") else wanted


def _current_stamp() -> tuple:
    try:
        return (CURRENT.stat().st_mtime, CURRENT.read_text(encoding="utf-8").strip())
    except OSError:
        return ()


_model_seen: tuple = ()  # current.txt as the detector last loaded it (undo updates it too)


def _watch_model() -> None:
    """Switch to a newly promoted model (current.txt changed) without a restart."""
    global _model_seen  # noqa: PLW0603
    _model_seen = _current_stamp()
    while True:
        time.sleep(30)
        stamp = _current_stamp()
        if stamp == _model_seen:
            continue
        _model_seen = stamp
        try:
            _det.refresh()
        except Exception as err:  # noqa: BLE001
            print(f"Model switch failed: {err}", flush=True)
            continue
        print(f"Now serving {_det.info['name']} ({_det.info['size']} px) on {_det.info['device']}", flush=True)


def _stop_when_idle() -> None:
    while IDLE_UNLOAD > 0:
        time.sleep(30)
        _det.stop_if_idle(IDLE_UNLOAD)


# ---- training -------------------------------------------------------------------------
_train_proc: subprocess.Popen | None = None
_train_lock = threading.Lock()
_train_stopping = False  # Stop training was pressed; cleared once the process is gone


def training_running() -> bool:
    return _train_proc is not None and _train_proc.poll() is None


# Repeat visitors (groups.py): on request only, in its own process.
_groups_proc: subprocess.Popen | None = None
_groups_lock = threading.Lock()


def groups_running() -> bool:
    return _groups_proc is not None and _groups_proc.poll() is None


def start_groups() -> bool:
    """False while one is running, or a training round (they'd fight over memory)."""
    global _groups_proc  # noqa: PLW0603
    with _groups_lock:
        if groups_running() or training_running():
            return False
        _groups_proc = subprocess.Popen(  # noqa: S603
            [sys.executable, str(Path(__file__).with_name("groups.py"))],
            cwd=WORK,
            env={**os.environ, "NW_DATASET": str(DATASET), "NW_WORK": str(WORK)},
            stdin=subprocess.DEVNULL,
            preexec_fn=(lambda: os.nice(10)) if hasattr(os, "nice") else None,  # noqa: PLW1509
        )
    return True


async def groups_get(_request: web.Request) -> web.Response:
    import groups  # noqa: PLC0415

    try:
        result = json.loads((WORK / "groups" / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = None
    if result and result.get("groups"):
        # A group whose photos were named since (here or in Home Assistant) is done with.
        rows = await asyncio.get_running_loop().run_in_executor(None, PHOTOS.rows)
        now = {r["id"]: r["name"] for r in rows}
        waiting = {i["id"] for i in INBOX.pending() if i.get("answer")}
        result["groups"] = [
            g for g in result["groups"]
            if all(p["id"] not in waiting and now.get(p["id"]) == g["kind"] for p in g["photos"])
        ]
    return web.json_response(
        {
            "running": groups_running(),
            "model_ready": groups.model_path(WORK).is_file(),
            "model_mb": groups.MODEL_MB,
            "result": result,
        }
    )


async def groups_start(_request: web.Request) -> web.Response:
    if not DATASET.is_dir():
        return web.json_response({"error": f"no dataset folder at {DATASET}"}, status=400)
    if not start_groups():
        return web.json_response({"error": "busy: it is already looking, or a training round is running"}, status=409)
    return web.json_response({"started": True})


def _train_env(conf: dict) -> dict:
    """train.py's environment from the settings."""
    env = {
        **os.environ,
        "NW_DATASET": str(DATASET),
        "NW_WORK": str(WORK),
        "NW_MODEL": str(MODEL_DIR),
        "NW_DEVICE": detect_device(),  # it scores the models the way the service runs them
        "NW_TRAIN_DEVICE": "cpu" if conf["train_device"] == "cpu" else "",
        "NW_TRAIN_MIN_NEW": str(conf["min_new"]),
        "NW_TRAIN_MIN_FIRST": str(conf["min_first"]),
        "NW_TRAIN_IMGSZ": str(conf["train_imgsz"]),
    }
    length = _LENGTHS.get(conf["train_length"])
    if length:
        env["NW_TRAIN_EPOCHS"], env["NW_TRAIN_PATIENCE"] = str(length[0]), str(length[1])
    if conf["train_imgsz"] > 960 and "NW_TRAIN_BATCH" not in os.environ:
        env["NW_TRAIN_BATCH"] = "4"  # bigger pictures: half the batch, so memory use stays about the same
    return env


def start_training(*args: str) -> bool:
    """Run train.py in its own low-priority process (never two at once). False if busy."""
    global _train_proc  # noqa: PLW0603
    with _train_lock:
        if training_running() or _train_stopping:
            return False
        TRAIN_DIR.mkdir(parents=True, exist_ok=True)
        log = TRAIN_DIR / "train.log"
        if log.exists() and log.stat().st_size > 5_000_000:
            log.replace(TRAIN_DIR / "train.log.1")
        env = _train_env(settings())
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"\n=== {datetime.now().isoformat(timespec='seconds')} train.py {' '.join(args)}\n")
            fh.flush()
            _train_proc = subprocess.Popen(  # noqa: S603
                [sys.executable, str(Path(__file__).with_name("train.py")), *args],
                cwd=WORK,
                env=env,
                stdout=fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                preexec_fn=(lambda: os.nice(10)) if hasattr(os, "nice") else None,  # noqa: PLW1509
                # Its own process group, so stopping it also ends its data-loading processes.
                start_new_session=hasattr(os, "killpg"),
            )
        print(f"Training started (pid {_train_proc.pid}); log in {log}", flush=True)
        return True


def stop_training() -> bool:
    """Ask the running round to stop (train.py records it as stopped and never promotes);
    it is killed if it hasn't ended after STOP_GRACE seconds. False if none is running."""
    global _train_stopping  # noqa: PLW0603
    with _train_lock:
        proc = _train_proc
        if proc is None or proc.poll() is not None:
            return False
        if _train_stopping:
            return True
        _train_stopping = True
        try:
            proc.terminate()  # SIGTERM to train.py only: its data loaders end with it
        except OSError:
            pass
    threading.Thread(target=_finish_stop, args=(proc,), daemon=True).start()
    print(f"Stopping training (pid {proc.pid})", flush=True)
    return True


def _finish_stop(proc: subprocess.Popen) -> None:
    global _train_stopping  # noqa: PLW0603
    try:
        proc.wait(STOP_GRACE)
    except subprocess.TimeoutExpired:
        print("Training didn't stop in time; killing it", flush=True)
    if hasattr(os, "killpg"):  # whatever is left of its process group
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    elif proc.poll() is None:
        proc.kill()
    proc.wait()
    try:
        status = _read_json(TRAIN_DIR / "status.json", {})
        if isinstance(status, dict) and status.get("state") == "running":
            # Killed before train.py could record it: record the stopped round here.
            history = _read_json(TRAIN_DIR / "history.json", [])
            history = history if isinstance(history, list) else []
            started = status.get("started")
            minutes = None
            try:
                minutes = round((datetime.now() - datetime.fromisoformat(started)).total_seconds() / 60, 1)
            except (TypeError, ValueError):
                pass
            history.append({"round": len(history) + 1, "time": started, "promoted": False, "stopped": True, "minutes": minutes})
            _write_json(TRAIN_DIR / "history.json", history)
            _write_json(
                TRAIN_DIR / "status.json",
                {**status, "state": "stopped", "stage": "stopped", "finished": datetime.now().isoformat(timespec="seconds")},
            )
    finally:
        with _train_lock:
            _train_stopping = False
    print("Training stopped", flush=True)


def _served_name() -> str:
    """The folder name in current.txt ("" when MegaDetector is served)."""
    try:
        return Path(CURRENT.read_text(encoding="utf-8").strip()).name
    except OSError:
        return ""


def _has_model(folder: Path) -> bool:
    return folder.is_dir() and any(folder.glob("*.xml"))


def undo_target(history) -> dict | None:
    """What Undo the last round would do: {"round": the promoted round being served, "to": the
    model folder before it ("" for MegaDetector)}, or None when there is nothing to undo."""
    promoted = [
        h for h in (history if isinstance(history, list) else [])
        if isinstance(h, dict) and h.get("promoted") and not h.get("undone") and h.get("model_dir")
    ]
    if not promoted or Path(promoted[-1]["model_dir"]).name != _served_name():
        return None
    models = CURRENT.parent
    back = next(
        (Path(h["model_dir"]).name for h in reversed(promoted[:-1]) if _has_model(models / Path(h["model_dir"]).name)),
        "",
    )
    return {"round": promoted[-1].get("round"), "to": back}


def undo_round() -> dict:
    """Serve the model from before the last promoted round again, and mark that round undone
    in the history. ValueError when it can't (a round is running, or nothing to undo)."""
    global _model_seen  # noqa: PLW0603
    with _train_lock:
        if training_running() or _train_stopping:
            raise ValueError("a training round is running")
        history = _read_json(TRAIN_DIR / "history.json", [])
        target = undo_target(history)
        if target is None:
            raise ValueError("there is no promoted round to undo")
        tmp = CURRENT.with_suffix(".tmp")
        tmp.write_text(target["to"], encoding="utf-8")  # empty: MegaDetector
        tmp.replace(CURRENT)
        for h in history:
            if isinstance(h, dict) and h.get("round") == target["round"] and h.get("promoted"):
                h["undone"] = datetime.now().isoformat(timespec="seconds")
        _write_json(TRAIN_DIR / "history.json", history)
    print(f"Undid round {target['round']}; back to {target['to'] or 'MegaDetector'}", flush=True)
    try:
        _det.refresh()
        _model_seen = _current_stamp()
    except Exception as err:  # noqa: BLE001 - the model watcher tries again
        print(f"Model switch failed: {err}", flush=True)
    return target


def settings() -> dict:
    """The detector and training settings: the environment's defaults with the saved changes on top."""
    saved = _read_json(SETTINGS_FILE, {})
    saved = saved if isinstance(saved, dict) else {}
    out = {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}
    if not out["train_days"]:
        out["train_days"] = [out["train_day"]]
    return out


def _clean_settings(changes: dict) -> dict:
    """Validated copies of the settings in changes; ValueError names a bad one."""
    out: dict = {}
    for key, value in changes.items():
        if key == "train_enabled":
            if not isinstance(value, bool):
                raise ValueError("train_enabled must be true or false")
            out[key] = value
        elif key == "train_day":
            if str(value).lower() not in _DAYS:
                raise ValueError(f"train_day must be one of {', '.join(_DAYS)}")
            out[key] = str(value).lower()
            out.setdefault("train_days", [out[key]])  # a page that picks one day
        elif key == "train_days":
            days = [str(d).lower() for d in value] if isinstance(value, list) else None
            if not days or any(d not in _DAYS for d in days):
                raise ValueError(f"train_days must be a list of one or more of {', '.join(_DAYS)}")
            out[key] = [d for d in _DAYS if d in days]  # week order, no repeats
            out["train_day"] = out[key][0]  # what an older page shows
        elif key == "train_when":
            if value not in _WHEN:
                raise ValueError(f"train_when must be one of {', '.join(_WHEN)}")
            out[key] = value
        elif key in ("train_hour", "min_new", "min_first"):
            low, high = {"train_hour": (0, 23), "min_new": (1, 10000), "min_first": (10, 1000)}[key]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{key} must be a whole number from {low} to {high}")
            out[key] = value
        elif key in ("train_device", "detect_device"):
            if value not in _DEVICES:
                raise ValueError(f"{key} must be one of {', '.join(_DEVICES)}")
            out[key] = value
        elif key == "train_length":
            if value not in _LENGTHS:
                raise ValueError(f"train_length must be one of {', '.join(_LENGTHS)}")
            out[key] = value
        elif key == "train_imgsz":
            if isinstance(value, bool) or value not in _SIZES:
                raise ValueError(f"train_imgsz must be one of {', '.join(map(str, _SIZES))}")
            out[key] = int(value)
        else:
            raise ValueError(f"unknown setting {key}")
    return out


_settings_lock = threading.Lock()


def save_settings(changes: dict) -> dict:
    clean = _clean_settings(changes)
    with _settings_lock:
        saved = _read_json(SETTINGS_FILE, {})
        saved = saved if isinstance(saved, dict) else {}
        device_before = {**DEFAULTS, **saved}.get("detect_device")
        saved = {**saved, **clean}
        _write_json(SETTINGS_FILE, saved)
    conf = settings()
    if conf["detect_device"] != device_before:
        # Reload the detector on the chosen device now, so /health shows what it really uses.
        try:
            _det.refresh()
            print(f"Detector now on {_det.info.get('device')}", flush=True)
        except Exception as err:  # noqa: BLE001 - the next request starts it again
            print(f"Detector reload failed: {err}", flush=True)
    return conf


_answered: dict = {}  # the last count: {"new": answered since the last round, "at": when}


_waiting = {"at": 0.0, "rows": []}  # the photos that need a box, as last listed
_waiting_lock = threading.Lock()
_sizes: dict = {}  # photo sizes already read
WAITING_FOR = 300  # seconds a listing is reused (it reads every saved photo's record)
WAITING_SENT = 200  # the most one /boxes answer lists


def waiting_for_box() -> list[dict]:
    """Answered animal photos training can't use until they are boxed, newest first, less
    those boxed or skipped on the web page and not yet applied by Home Assistant."""
    with _waiting_lock:
        if not _waiting["at"] or time.monotonic() - _waiting["at"] > WAITING_FOR:
            try:
                from train import waiting_for_box as listing  # noqa: PLC0415 - light: no training libraries

                _waiting["rows"] = [
                    {"day": s.jpg.parent.name, "id": s.jpg.stem, "name": s.name,
                     "camera": str(s.meta.get("camera") or ""), "time": s.time, "why": s.why}
                    for s in listing(DATASET, WORK, _sizes)
                ] if DATASET.is_dir() else []
            except Exception as err:  # noqa: BLE001 - listed again next time
                print(f"Listing the photos that need a box failed: {err}", flush=True)
            _waiting["at"] = time.monotonic()
        rows = _waiting["rows"]
    done = {i["id"] for i in INBOX.pending() if i.get("box") or i.get("skip_box")}
    return [r for r in rows if r["id"] not in done]


def count_new_answered() -> int | None:
    """Photos answered (confirmed) since the last real round, or None before the first round
    or when the dataset can't be read. Counted the way train.py counts them."""
    try:
        from train import load_samples  # noqa: PLC0415 - light: no training libraries

        history = _read_json(TRAIN_DIR / "history.json", [])
        last = next(
            (h for h in reversed(history) if isinstance(h, dict) and "confirmed" in h and not h.get("error") and not h.get("stopped")),
            None,
        )
        confirmed = sum(1 for x in load_samples(DATASET) if x.trust == "confirmed")
    except Exception as err:  # noqa: BLE001 - counted again next time
        print(f"Counting answered photos failed: {err}", flush=True)
        return None
    new = None if last is None else confirmed - last["confirmed"]
    _answered.update(new=new, at=datetime.now().isoformat(timespec="seconds"))
    return new


def _schedule_training() -> None:
    """schedule: once on each chosen day from the chosen hour (the host's local time).
    count: as soon as min_new new photos are answered, counted every few minutes.
    Either way train.py --if-needed, which also checks there are enough (and, before the
    first round, enough answered animal photos). The settings are read every minute, so
    changes apply without a restart."""
    done_on = None
    counted = 0.0
    while True:
        time.sleep(60)
        conf, now = settings(), datetime.now()
        if not conf["train_enabled"] or not DATASET.is_dir() or training_running():
            continue
        if conf["train_when"] == "count":
            if time.monotonic() - counted < COUNT_EVERY:
                continue
            counted = time.monotonic()
            new = count_new_answered()
            # Before the first round, train.py waits for min_first answered animal photos.
            if new is None or new >= conf["min_new"]:
                if start_training("--if-needed"):
                    counted = time.monotonic() + 3600  # a skipped first round: not again for an hour
        elif (
            _DAYS[now.weekday()] in conf["train_days"]
            and now.hour >= conf["train_hour"]
            and done_on != now.date()
            and start_training("--if-needed")
        ):
            done_on = now.date()


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def _restart_on_new_code() -> None:
    """The code can live in a folder on the host (./app) so updates are a file copy: when a
    .py file changes, exit between requests and let Docker's restart policy start the new
    code. A bulk scan or a training round in progress is never cut short."""
    here = Path(__file__).parent

    def stamp() -> dict[str, float]:
        return {f.name: f.stat().st_mtime for f in here.glob("*.py")}

    started = stamp()
    while True:
        time.sleep(60)
        if (
            stamp() != started
            and not any(s.state in ("queued", "running") for s in SCANS.values())
            and not training_running()
            and not groups_running()
        ):
            print("New code found; restarting", flush=True)
            os._exit(0)


_det = DetectorProcess()
_det.refresh()  # fail fast at start if no model can load
print(f"Serving {_det.info['name']} ({_det.info['size']} px, labels {_det.info['labels']}) on {_det.info['device']}", flush=True)

threading.Thread(target=_stop_when_idle, daemon=True).start()
threading.Thread(target=_restart_on_new_code, daemon=True).start()
threading.Thread(target=_watch_model, daemon=True).start()
threading.Thread(target=_schedule_training, daemon=True).start()


def detect(img: Image.Image) -> list[dict]:
    """Detections from the model being served (used by /detect and bulk scans)."""
    return _det.detect(img)


def open_small(data: bytes) -> tuple[Image.Image, int, int]:
    """Decode an image no bigger than the model needs (JPEG decodes at 1/2, 1/4 or 1/8 scale
    directly), and return it with the original width and height."""
    img = Image.open(BytesIO(data))
    ow, oh = img.size
    k = min(1.0, (DECODE_PIXELS / (ow * oh)) ** 0.5)
    img.draft("RGB", (int(ow * k), int(oh * k)))
    return img.convert("RGB"), ow, oh


def scale_boxes(found: list[dict], img: Image.Image, ow: int, oh: int) -> list[dict]:
    """Boxes from a reduced decode, back in the original image's pixels."""
    sx, sy = ow / img.width, oh / img.height
    if sx != 1 or sy != 1:
        for d in found:
            x1, y1, x2, y2 = d["box"]
            d["box"] = [round(x1 * sx), round(y1 * sy), round(x2 * sx), round(y2 * sy)]
    return found


async def health(_request: web.Request) -> web.Response:
    info = _det.info
    return web.json_response(
        {
            "ok": True,
            "version": VERSION,
            "device": info.get("device"),  # what the detector really runs on (Detects with)
            "model": info.get("name"),
            "trained": info.get("dir") != str(MODEL_DIR),
            "size": info.get("size"),
            "labels": info.get("labels", []),
            # The animals it can name, and the confidence from which each name can be trusted.
            "names": info.get("names", []),
            "sure": info.get("sure", {}),
            # People and vehicles: from which score a photo with no animal found really had none.
            "clear": info.get("clear", {}),
            # Per name, [right, test photos] from the round that made the model.
            "accuracy": {
                name: [score.get("right", 0), score.get("photos", 0)]
                for name, score in (info.get("per_name") or {}).items()
            },
            "loaded": _det.loaded,  # the detector process is running (it stops when idle)
            # How the last picture went (a service can be up while every picture fails), and
            # why it is on the CPU when the GPU refused a picture.
            "last_detect": _det.last,
            "gpu_error": _det.gpu_error,
            "training": training_running(),
            "available": info.get("available", []),  # what OpenVINO can use here (CPU, GPU, NPU)
            "dri": sorted(p.name for p in Path("/dev/dri").glob("*")) if Path("/dev/dri").exists() else [],
        }
    )


async def train_start(_request: web.Request) -> web.Response:
    if not DATASET.is_dir():
        return web.json_response({"error": f"no dataset folder at {DATASET}"}, status=400)
    if not await asyncio.get_running_loop().run_in_executor(None, start_training):
        return web.json_response({"error": "a training round is already running"}, status=409)
    return web.json_response({"started": True})


async def train_stop(_request: web.Request) -> web.Response:
    if not await asyncio.get_running_loop().run_in_executor(None, stop_training):
        return web.json_response({"error": "no training round is running"}, status=409)
    return web.json_response({"stopping": True})


async def train_undo(_request: web.Request) -> web.Response:
    try:
        target = await asyncio.get_running_loop().run_in_executor(None, undo_round)
    except ValueError as err:
        return web.json_response({"error": str(err)}, status=409)
    return web.json_response({"undone": target["round"], "serving": _det.info.get("name")})


async def train_status(_request: web.Request) -> web.Response:
    history = _read_json(TRAIN_DIR / "history.json", [])
    conf = settings()
    running = training_running()
    return web.json_response(
        {
            "running": running,
            "stopping": running and _train_stopping,
            # The round Undo the last round would undo, and the model it goes back to.
            "undo": None if running or _train_stopping else undo_target(history),
            "enabled": conf["train_enabled"],
            "schedule": f"after {conf['min_new']} new answered photos"
            if conf["train_when"] == "count"
            else f"{', '.join(conf['train_days'])} from {conf['train_hour']}:00",
            # Answered since the last round, as last counted (count mode counts every few minutes).
            "answered_new": _answered.get("new"),
            "settings": conf,
            "dataset": DATASET.is_dir(),
            "serving": _det.info.get("name"),
            "status": _read_json(TRAIN_DIR / "status.json", {}),
            "rounds": len(history),
            "last": history[-1] if history else None,
        }
    )


def _compact(entry: dict) -> dict:
    """A history entry without the long photo id lists."""
    out = dict(entry)
    for key in ("before", "after"):
        if isinstance(out.get(key), dict):
            out[key] = {k: v for k, v in out[key].items() if not k.endswith("_ids")}
    return out


async def train_history(_request: web.Request) -> web.Response:
    history = _read_json(TRAIN_DIR / "history.json", [])
    return web.json_response([_compact(e) for e in history if isinstance(e, dict)])


async def settings_get(_request: web.Request) -> web.Response:
    return web.json_response(
        {"settings": settings(), "days": _DAYS, "when": _WHEN, "devices": _DEVICES, "lengths": list(_LENGTHS), "sizes": _SIZES}
    )


async def settings_set(request: web.Request) -> web.Response:
    try:
        changes = await request.json()
        if not isinstance(changes, dict):
            raise ValueError("send an object of settings")
        conf = await asyncio.get_running_loop().run_in_executor(None, save_settings, changes)
    except ValueError as err:
        return web.json_response({"error": str(err)}, status=400)
    return web.json_response({"settings": conf})


async def photos_names(_request: web.Request) -> web.Response:
    """The names the Photos tool offers: the photos' own names (how many are answered and boxed),
    the reasons a photo can have no animal, and what the detector can name."""
    loop = asyncio.get_running_loop()
    names = await loop.run_in_executor(None, lambda: PHOTOS.names({r["id"] for r in waiting_for_box()}))
    known = {n["name"].lower() for n in names}
    choices = [n["name"] for n in names] + [m for m in _det.info.get("names", []) if m.lower() not in known and m != "animal"]
    choices += [u for u in photos.UNKNOWN_CHOICES if u.lower() not in {c.lower() for c in choices}]
    return web.json_response({"names": names, "choices": choices, "reasons": list(photos.EMPTY_REASONS)})


_TRIAL: dict = {"state": "idle"}


async def ask_endpoint(request: web.Request) -> web.Response:
    """Home Assistant's AI model "NAS AI": the prompt and photos go to the local model."""
    import base64  # noqa: PLC0415
    import binascii  # noqa: PLC0415

    import llm  # noqa: PLC0415

    try:
        body = await request.json()
        prompt = str(body["prompt"])
        images = [base64.b64decode(i) for i in body.get("images") or []]
    except (ValueError, KeyError, TypeError, binascii.Error):
        return web.json_response({"error": "send {prompt, images: [base64]}"}, status=400)
    started = time.monotonic()
    try:
        text = await llm.ask(prompt, images)
    except (llm.LLMError, UnidentifiedImageError, OSError) as err:
        return web.json_response({"error": str(err)}, status=502)
    return web.json_response({"text": text, "ms": round((time.monotonic() - started) * 1000)})


async def llm_get(_request: web.Request) -> web.Response:
    import llm  # noqa: PLC0415

    return web.json_response(await llm.ping())


async def llm_trial_get(_request: web.Request) -> web.Response:
    return web.json_response({k: v for k, v in _TRIAL.items() if k != "stop"})


async def llm_trial_start(request: web.Request) -> web.Response:
    """Ask the local model about photos you already answered and count how often it agrees."""
    import llm  # noqa: PLC0415
    from train import load_samples  # noqa: PLC0415 - light: no training libraries

    if _TRIAL.get("state") == "running":
        return web.json_response({"error": "a trial is already running"}, status=409)
    try:
        count = max(2, min(200, int((await request.json()).get("n", 30))))
    except (ValueError, TypeError, AttributeError):
        count = 30
    loop = asyncio.get_running_loop()
    samples = await loop.run_in_executor(None, load_samples, DATASET)
    counts: dict[str, int] = {}
    for s in samples:
        if s.animal and s.trust == "confirmed" and s.name.lower() not in ("animal", "") and not s.unknown:
            counts[s.name] = counts.get(s.name, 0) + 1
    names = [n for n, c in sorted(counts.items(), key=lambda kv: -kv[1]) if c >= 12]
    _TRIAL.clear()
    _TRIAL.update(state="running", names=names)
    task = asyncio.create_task(llm.trial(samples, names, count, _TRIAL))
    request.app["trial_task"] = task
    return web.json_response({"started": True, "n": count, "names": names})


async def boxes_get(_request: web.Request) -> web.Response:
    """The photos that need a box, for Home Assistant's list."""
    rows = await asyncio.get_running_loop().run_in_executor(None, waiting_for_box)
    return web.json_response({"total": len(rows), "items": rows[:WAITING_SENT]})


async def photos_list(request: web.Request) -> web.Response:
    q = request.query
    try:
        offset = max(0, int(q.get("offset", 0)))
    except ValueError:
        offset = 0
    page = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: PHOTOS.page(
            q.get("name", ""), q.get("need_box") == "1", offset, need={r["id"] for r in waiting_for_box()}
        ),
    )
    waiting = {i["id"]: i for i in INBOX.pending()}
    for item in page["items"]:
        mine = waiting.get(item["id"])
        if mine:
            item["waiting"] = {k: mine.get(k) for k in ("box", "clear_box", "answer", "skip_box")}
    return web.json_response(page)


async def photo_file(request: web.Request) -> web.StreamResponse:
    day, sid = request.match_info["day"], request.match_info["id"]
    small = request.query.get("small") == "1"
    path = await asyncio.get_running_loop().run_in_executor(None, (PHOTOS.thumb if small else PHOTOS.jpg), day, sid)
    if path is None:
        return web.json_response({"error": "no such photo"}, status=404)
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


async def reference_candidates(request: web.Request) -> web.Response:
    """The clearest answered photos of one animal, to pick its reference photo from."""
    name = request.query.get("name", "")
    found = await asyncio.get_running_loop().run_in_executor(None, PHOTOS.best, name)
    return web.json_response({"photos": found})


async def reference_crop(request: web.Request) -> web.Response:
    day, sid = request.match_info["day"], request.match_info["id"]
    body = await asyncio.get_running_loop().run_in_executor(None, PHOTOS.cut, day, sid)
    if body is None:
        return web.json_response({"error": "no such photo"}, status=404)
    return web.Response(body=body, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"})


async def marks_add(request: web.Request) -> web.Response:
    """A box and/or a name for a photo, kept until Home Assistant has applied it."""
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("send an object")
        item = INBOX.add(
            str(body.get("day", "")), str(body.get("id", "")), body.get("box"),
            bool(body.get("clear_box")), body.get("answer"), body.get("reference"), body.get("reference_box"),
            bool(body.get("skip_box")),
        )
    except ValueError as err:
        return web.json_response({"error": str(err)}, status=400)
    return web.json_response({"waiting": item})


async def inbox_get(_request: web.Request) -> web.Response:
    return web.json_response({"items": INBOX.pending()})


async def inbox_ack(request: web.Request) -> web.Response:
    try:
        body = await request.json()
        applied = [(str(i["id"]), float(i["time"])) for i in body.get("applied", [])]
    except (ValueError, KeyError, TypeError, AttributeError):
        return web.json_response({"error": "send applied: [{id, time}]"}, status=400)
    done = INBOX.ack(applied)
    PHOTOS.forget()  # Home Assistant just changed those photos' records
    return web.json_response({"done": done})


async def ui_page(_request: web.Request) -> web.Response:
    return web.FileResponse(UI_DIR / "ui.html", headers={"Cache-Control": "no-cache"})


async def ui_shared(_request: web.Request) -> web.Response:
    """The wording this page shares with the Detector tab in Home Assistant."""
    return web.FileResponse(UI_DIR / "detector-ui.js", headers={"Cache-Control": "no-cache"})


async def ui_home(_request: web.Request) -> web.Response:
    """Home Assistant's settings, drawn on this page."""
    return web.FileResponse(UI_DIR / "home-ui.js", headers={"Cache-Control": "no-cache"})


async def ui_alerts(_request: web.Request) -> web.Response:
    """The Alerts tab of Home Assistant's sidebar page (a copy of the integration's file)."""
    return web.FileResponse(UI_DIR / "neighborhood-watch-alerts.js", headers={"Cache-Control": "no-cache"})


async def ui_alerts_mount(_request: web.Request) -> web.Response:
    return web.FileResponse(UI_DIR / "alerts-mount.js", headers={"Cache-Control": "no-cache"})


async def ui_logo(request: web.Request) -> web.Response:
    # The page's logo: logo.png on a light page, logo-light.png on a dark one.
    return web.FileResponse(UI_DIR / request.path.lstrip("/"), headers={"Cache-Control": "public, max-age=86400"})


async def ui_font(_request: web.Request) -> web.Response:
    return web.FileResponse(UI_DIR / "GoogleSans.woff2", headers={"Cache-Control": "public, max-age=31536000"})


def _detect_bytes(data: bytes) -> tuple[list[dict], int, int, int]:
    start = time.perf_counter()
    img, ow, oh = open_small(data)
    found = scale_boxes(detect(img), img, ow, oh)
    return found, ow, oh, round((time.perf_counter() - start) * 1000)


async def wake_endpoint(_request: web.Request) -> web.Response:
    """Answers at once; the model loads behind it."""

    def load() -> None:
        try:
            _det.wake()
        except Exception as err:  # noqa: BLE001 - the next detect says what's wrong
            print(f"Waking the detector failed: {err}", flush=True)

    loaded = _det.loaded
    asyncio.get_running_loop().run_in_executor(None, load)
    return web.json_response({"loaded": loaded})


async def detect_endpoint(request: web.Request) -> web.Response:
    body = await request.read()
    try:
        # Decoding and inference run off the event loop so /health and scans stay responsive.
        detections, ow, oh, ms = await asyncio.get_running_loop().run_in_executor(None, _detect_bytes, body)
    except (UnidentifiedImageError, OSError) as err:
        return web.json_response({"error": f"not an image: {err}"}, status=400)
    except Exception as err:  # noqa: BLE001 - e.g. the GPU failed
        _det.last = {"ok": False, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "error": str(err).strip()[-300:]}
        return web.json_response({"error": f"detection failed: {err}"}, status=500)
    _det.last = {"ok": True, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    return web.json_response(
        {
            "width": ow,
            "height": oh,
            "ms": ms,
            "device": _det.info.get("device"),
            "detections": detections,
        }
    )


def _folder(rel: str) -> Path | None:
    root = SCAN_ROOT.resolve()
    target = (root / rel.strip().lstrip("/\\")).resolve()
    if target != root and root not in target.parents:
        return None
    return target if target.is_dir() else None


async def scan_start(request: web.Request) -> web.Response:
    import scan as scanning  # noqa: PLC0415

    # Everything is checked before the scan is registered, so a bad request can't leave a
    # "queued" scan behind (which would also block restarting on new code).
    try:
        body = await request.json()
        threshold, step = float(body.get("threshold", 0.25)), float(body.get("step", 1.0))
        rel = str(body.get("path", ""))
    except (ValueError, TypeError, AttributeError):
        return web.json_response({"error": "bad request"}, status=400)
    if any(s.state in ("queued", "running") for s in SCANS.values()):
        return web.json_response({"error": "a scan is already running"}, status=409)
    folder = _folder(rel)
    if folder is None:
        return web.json_response({"error": "no such folder under the scan root"}, status=404)
    _prune_scans()
    job = scanning.Scan(path=str(folder.relative_to(SCAN_ROOT.resolve())) or ".")
    SCANS[job.id] = job

    def run() -> None:
        try:
            scanning.run_scan(job, folder, WORK, detect, threshold, step)
        except Exception as err:  # noqa: BLE001
            print(f"Scan {job.id} failed: {err}", flush=True)
            if job.state in ("queued", "running"):
                job.state = "error"

    asyncio.get_running_loop().run_in_executor(None, run)
    return web.json_response({"id": job.id})


def _prune_scans() -> None:
    finished = [sid for sid, s in SCANS.items() if s.state not in ("queued", "running")]
    for sid in finished[: max(0, len(finished) - KEEP_SCANS + 1)]:
        SCANS.pop(sid, None)
        shutil.rmtree(WORK / sid, ignore_errors=True)


async def scan_status(request: web.Request) -> web.Response:
    job = SCANS.get(request.match_info["id"])
    if job is None:
        return web.json_response({"error": "unknown scan"}, status=404)
    return web.json_response(job.summary())


async def scan_frame(request: web.Request) -> web.Response:
    sid, n = request.match_info["id"], request.match_info["n"]
    if sid not in SCANS or not n.isdigit():
        return web.Response(status=404)
    path = WORK / sid / f"{n}.jpg"
    if not path.exists():
        return web.Response(status=404)
    return web.Response(body=path.read_bytes(), content_type="image/jpeg")


async def scan_report(request: web.Request) -> web.Response:
    import scan as scanning  # noqa: PLC0415

    job = SCANS.get(request.match_info["id"])
    if job is None or job.state != "done":
        return web.json_response({"error": "scan not finished"}, status=409)
    try:
        body = await request.json()
        names = body.get("names") or {}
        if not isinstance(names, dict):
            raise TypeError("names is not an object")
    except (ValueError, TypeError, AttributeError):
        return web.json_response({"error": "bad request"}, status=400)
    for visit in job.visits:
        named = names.get(str(visit.n))
        named = named if isinstance(named, dict) else {}
        visit.animal = named.get("animal") or visit.animal
        visit.label_confidence = named.get("confidence") or visit.label_confidence
    folder = _folder(job.path)
    if folder is None:
        return web.json_response({"error": "the scanned folder is gone"}, status=404)
    target = await asyncio.get_running_loop().run_in_executor(None, scanning.write_report, job, folder, WORK)
    return web.json_response({"report": str(target.relative_to(SCAN_ROOT.resolve()))})


def make_app() -> web.Application:
    import home  # noqa: PLC0415

    app = web.Application(client_max_size=32 * 1024 * 1024)
    app.add_routes(home.routes(home.Home(WORK / "home.json")))
    app.add_routes(
        [
            web.get("/health", health),
            web.post("/detect", detect_endpoint),
            web.get("/wake", wake_endpoint),
            web.post("/scan", scan_start),
            web.get("/scan/{id}", scan_status),
            web.get("/scan/{id}/frame/{n}", scan_frame),
            web.post("/scan/{id}/report", scan_report),
            web.post("/train", train_start),
            web.get("/train", train_status),
            web.post("/train/stop", train_stop),
            web.post("/train/undo", train_undo),
            web.get("/train/history", train_history),
            web.get("/photos", photos_list),
            web.get("/photos/names", photos_names),
            web.get("/photo/{day}/{id}", photo_file),
            web.get("/reference/candidates", reference_candidates),
            web.get("/reference/crop/{day}/{id}", reference_crop),
            web.post("/marks", marks_add),
            web.get("/boxes", boxes_get),
            web.post("/ask", ask_endpoint),
            web.get("/llm", llm_get),
            web.get("/llm/trial", llm_trial_get),
            web.post("/llm/trial", llm_trial_start),
            web.get("/inbox", inbox_get),
            web.post("/inbox/ack", inbox_ack),
            web.get("/groups", groups_get),
            web.post("/groups", groups_start),
            web.get("/settings", settings_get),
            web.post("/settings", settings_set),
            web.get("/", ui_page),
            web.get("/detector-ui.js", ui_shared),
            web.get("/home-ui.js", ui_home),
            web.get("/neighborhood-watch-alerts.js", ui_alerts),
            web.get("/alerts-mount.js", ui_alerts_mount),
            web.get("/logo.png", ui_logo),
            web.get("/logo-light.png", ui_logo),
            web.get("/GoogleSans.woff2", ui_font),
        ]
    )
    return app


if __name__ == "__main__":
    web.run_app(make_app(), port=int(os.environ.get("NW_PORT", "8765")))
