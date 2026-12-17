#!/usr/bin/env python3
"""Cat litter-box monitor for Windows.

Pipeline:
  go2rtc SD RTSP -> motion gate -> YOLO11n ONNX (cat/person) -> ROI state machine
  go2rtc HD RTSP -> ffmpeg stream-copy recording while a visit is in progress
  events -> SQLite + local outbox -> HTTP POST to a configurable receiver
            (intended: Muse reachable over Tailscale, which forwards to WeChat)

Only loopback RTSP URLs are used by default; no account or token is baked in.
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(__file__).resolve().parent

DEFAULT_CONFIG: dict[str, Any] = {
    "streams": {
        "sd_rtsp": "rtsp://127.0.0.1:8554/dadu_litter_sd",
        "hd_rtsp": "rtsp://127.0.0.1:8554/dadu_litter_hd",
        "sd_width": 848,
        "sd_height": 480,
        "sd_fps": 5,
    },
    "roi_polygon": [[0.40, 0.30], [0.88, 0.30], [0.88, 0.92], [0.40, 0.92]],
    "model": {
        "path": "models/yolo11n.onnx",
        "input_size": 640,
        "confidence": 0.35,
        "providers": ["DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider"],
    },
    "detection": {
        "inference_fps": 2.0,
        "idle_inference_interval_sec": 2.0,
        "motion_ratio_threshold": 0.004,
        "entry_confirm_sec": 12,
        "exit_confirm_sec": 10,
        "merge_gap_sec": 45,
        "long_stay_sec": 480,
        "max_visit_sec": 900,
        "defecation_min_duration_sec": 90,
        "defecation_digging_score": 0.55,
        "frame_timeout_sec": 30,
    },
    "recording": {
        "ffmpeg_path": "tools/ffmpeg/bin/ffmpeg.exe",
        "enabled": True,
        "max_duration_sec": 900,
    },
    "storage": {
        "data_dir": "data",
        "screenshot_retention_days": 30,
        "video_retention_days": 30,
    },
    "push": {
        "url": "",
        "token": "",
        "timeout_sec": 30,
        "retry_base_sec": 15,
        "retry_max_sec": 900,
    },
    "stats_web": {"enabled": True, "host": "127.0.0.1", "port": 8766},
}


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: Path) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.exists():
        cfg = deep_merge(cfg, json.loads(path.read_text(encoding="utf-8")))
    return cfg


def resolve_path(value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else BASE_DIR / p


def now_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Pure state machine (unit-tested in test_state_machine.py)
# ---------------------------------------------------------------------------

@dataclass
class StateMachineConfig:
    entry_confirm_sec: float = 12
    exit_confirm_sec: float = 10
    merge_gap_sec: float = 45
    long_stay_sec: float = 480
    max_visit_sec: float = 900
    defecation_min_duration_sec: float = 90
    defecation_digging_score: float = 0.55


@dataclass
class VisitEvent:
    event_id: str
    entry_time: float
    confirm_time: float = 0.0
    exit_time: Optional[float] = None
    duration_sec: float = 0.0
    digging_score: float = 0.0
    suspected_defecation: bool = False
    merged_returns: int = 0


class LitterStateMachine:
    """Turns per-frame (cat_in_roi, person_in_roi, motion) into visit events.

    Timers accumulate only while no person is in the ROI, so cleaning the
    litter box pauses judgement instead of producing false visits.
    Actions returned by update(): list of (action_name, VisitEvent).
    Actions: candidate_started, candidate_discarded, entry_confirmed,
             exit_pending, resumed, exit_confirmed, long_stay.
    """

    def __init__(self, cfg: Optional[StateMachineConfig] = None):
        self.cfg = cfg or StateMachineConfig()
        self.state = "idle"  # idle | candidate | in_box | cooldown
        self.event: Optional[VisitEvent] = None
        self._last_ts: Optional[float] = None
        self._candidate_elapsed = 0.0
        self._candidate_absent = 0.0
        self._absent_elapsed = 0.0
        self._cooldown_elapsed = 0.0
        self._dwell_elapsed = 0.0
        self._digging_sum = 0.0
        self._digging_samples = 0
        self._long_stay_sent = False
        self._exit_candidate_start: Optional[float] = None

    def _reset(self) -> None:
        self.state = "idle"
        self.event = None
        self._candidate_elapsed = 0.0
        self._candidate_absent = 0.0
        self._absent_elapsed = 0.0
        self._cooldown_elapsed = 0.0
        self._dwell_elapsed = 0.0
        self._digging_sum = 0.0
        self._digging_samples = 0
        self._long_stay_sent = False
        self._exit_candidate_start = None

    def update(self, ts: float, cat_in_roi: bool, person_in_roi: bool = False,
               motion_score: float = 0.0) -> list[tuple[str, VisitEvent]]:
        actions: list[tuple[str, VisitEvent]] = []
        dt = 0.0 if self._last_ts is None else max(0.0, ts - self._last_ts)
        self._last_ts = ts
        if person_in_roi:
            return actions  # paused: freeze every timer

        if self.state == "idle":
            if cat_in_roi:
                self.event = VisitEvent(event_id=uuid.uuid4().hex, entry_time=ts)
                self.state = "candidate"
                self._candidate_elapsed = 0.0
                actions.append(("candidate_started", self.event))
            return actions

        assert self.event is not None
        ev = self.event

        if self.state == "candidate":
            if not cat_in_roi:
                self._candidate_absent += dt
                if self._candidate_absent >= 2.0:
                    actions.append(("candidate_discarded", ev))
                    self._reset()
                return actions
            self._candidate_absent = 0.0
            self._candidate_elapsed += dt
            self._accumulate_digging(motion_score)
            if self._candidate_elapsed >= self.cfg.entry_confirm_sec:
                ev.confirm_time = ts
                self._dwell_elapsed = ts - ev.entry_time
                self.state = "in_box"
                actions.append(("entry_confirmed", ev))
            return actions

        if self.state == "in_box":
            self._dwell_elapsed += dt
            if cat_in_roi:
                self._absent_elapsed = 0.0
                self._exit_candidate_start = None
                self._accumulate_digging(motion_score)
            else:
                if self._exit_candidate_start is None:
                    self._exit_candidate_start = ts
                self._absent_elapsed += dt
                if self._absent_elapsed >= self.cfg.exit_confirm_sec:
                    ev.exit_time = self._exit_candidate_start
                    self.state = "cooldown"
                    self._cooldown_elapsed = 0.0
                    actions.append(("exit_pending", ev))
                    return actions
            if self._dwell_elapsed >= self.cfg.max_visit_sec:
                # Safety cap: never let a visit (and its HD recording) run
                # forever if exit detection gets stuck.
                ev.exit_time = ts
                ev.duration_sec = max(0.0, ts - ev.entry_time)
                ev.digging_score = (self._digging_sum / self._digging_samples
                                    if self._digging_samples else 0.0)
                ev.suspected_defecation = (
                    ev.duration_sec >= self.cfg.defecation_min_duration_sec
                    or ev.digging_score >= self.cfg.defecation_digging_score)
                actions.append(("exit_confirmed", ev))
                self._reset()
                return actions
            if (not self._long_stay_sent
                    and self._dwell_elapsed >= self.cfg.long_stay_sec):
                self._long_stay_sent = True
                ev.duration_sec = self._dwell_elapsed
                actions.append(("long_stay", ev))
            return actions

        if self.state == "cooldown":
            self._cooldown_elapsed += dt
            if cat_in_roi:
                # Returned within the merge window: same visit continues.
                ev.merged_returns += 1
                ev.exit_time = None
                self._absent_elapsed = 0.0
                self._exit_candidate_start = None
                self.state = "in_box"
                actions.append(("resumed", ev))
                return actions
            if self._cooldown_elapsed >= self.cfg.merge_gap_sec:
                ev.duration_sec = max(0.0, (ev.exit_time or ts) - ev.entry_time)
                ev.digging_score = (self._digging_sum / self._digging_samples
                                    if self._digging_samples else 0.0)
                ev.suspected_defecation = (
                    ev.duration_sec >= self.cfg.defecation_min_duration_sec
                    or ev.digging_score >= self.cfg.defecation_digging_score)
                actions.append(("exit_confirmed", ev))
                self._reset()
            return actions

        return actions

    def _accumulate_digging(self, motion_score: float) -> None:
        # motion_score is a normalized 0..1 ROI motion intensity sample.
        self._digging_sum += max(0.0, min(1.0, motion_score))
        self._digging_samples += 1


# ---------------------------------------------------------------------------
# Storage, outbox, push
# ---------------------------------------------------------------------------

class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.screenshot_dir = data_dir / "screenshots"
        self.video_dir = data_dir / "videos"
        self.tmp_dir = data_dir / "tmp"
        self.outbox_dir = data_dir / "outbox"
        for d in (self.screenshot_dir, self.video_dir, self.tmp_dir, self.outbox_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / "events.db"
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS visits (
                    event_id TEXT PRIMARY KEY,
                    entry_time TEXT, confirm_time TEXT, exit_time TEXT,
                    duration_sec REAL, digging_score REAL,
                    suspected_defecation INTEGER, merged_returns INTEGER,
                    screenshot_path TEXT, video_path TEXT
                );
                CREATE TABLE IF NOT EXISTS system_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT, type TEXT, detail TEXT
                );
                CREATE TABLE IF NOT EXISTS offline_periods (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_ts TEXT, end_ts TEXT, duration_sec REAL
                );
                """)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def upsert_visit(self, ev: VisitEvent, screenshot: Optional[Path] = None,
                     video: Optional[Path] = None) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """INSERT INTO visits VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(event_id) DO UPDATE SET
                     confirm_time=excluded.confirm_time,
                     exit_time=excluded.exit_time,
                     duration_sec=excluded.duration_sec,
                     digging_score=excluded.digging_score,
                     suspected_defecation=excluded.suspected_defecation,
                     merged_returns=excluded.merged_returns,
                     screenshot_path=COALESCE(excluded.screenshot_path, visits.screenshot_path),
                     video_path=COALESCE(excluded.video_path, visits.video_path)""",
                (ev.event_id, now_iso(ev.entry_time),
                 now_iso(ev.confirm_time) if ev.confirm_time else None,
                 now_iso(ev.exit_time) if ev.exit_time else None,
                 round(ev.duration_sec, 1), round(ev.digging_score, 3),
                 int(ev.suspected_defecation), ev.merged_returns,
                 str(screenshot) if screenshot else None,
                 str(video) if video else None))

    def system_event(self, type_: str, detail: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO system_events(ts,type,detail) VALUES (?,?,?)",
                         (now_iso(), type_, detail))

    def offline_period(self, start_ts: float, end_ts: float) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO offline_periods(start_ts,end_ts,duration_sec) VALUES (?,?,?)",
                (now_iso(start_ts), now_iso(end_ts), round(end_ts - start_ts, 1)))

    def cleanup(self, screenshot_days: int, video_days: int, log: logging.Logger) -> None:
        cutoff = time.time() - screenshot_days * 86400
        for p in self.screenshot_dir.glob("*.jpg"):
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
        cutoff = time.time() - video_days * 86400
        for p in self.video_dir.glob("*.mp4"):
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
        for p in self.tmp_dir.glob("*"):
            if p.stat().st_mtime < time.time() - 86400:
                p.unlink(missing_ok=True)
        log.debug("retention cleanup done")


class Outbox:
    """File-backed push queue: survives restarts, retries with backoff."""

    def __init__(self, store: Store, cfg: dict, log: logging.Logger):
        self.dir = store.outbox_dir
        self.cfg = cfg
        self.log = log
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def enqueue(self, payload: dict, screenshot: Optional[Path] = None,
                video: Optional[Path] = None) -> None:
        item = {
            "payload": payload,
            "screenshot": str(screenshot) if screenshot else None,
            "video": str(video) if video else None,
            "attempts": 0,
            "next_retry": 0,
        }
        name = f"{payload['event_id']}_{payload['type']}.json"
        tmp = self.dir / (name + ".tmp")
        tmp.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.dir / name)
        self.log.info("queued push %s", name)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="outbox")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._drain_once()
            except Exception:
                self.log.exception("outbox drain failed")
            self._stop.wait(5)

    def _drain_once(self) -> None:
        url = (self.cfg.get("url") or "").strip()
        if not url:
            return  # receiver not configured yet; keep queueing locally
        for path in sorted(self.dir.glob("*.json")):
            if self._stop.is_set():
                return
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                self.log.exception("bad outbox item %s", path.name)
                path.rename(path.with_suffix(".bad"))
                continue
            if item.get("next_retry", 0) > time.time():
                continue
            if self._send(url, item):
                path.unlink(missing_ok=True)
            else:
                item["attempts"] = item.get("attempts", 0) + 1
                delay = min(self.cfg.get("retry_max_sec", 900),
                            self.cfg.get("retry_base_sec", 15) * (2 ** min(item["attempts"], 6)))
                item["next_retry"] = time.time() + delay
                path.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")

    def _send(self, url: str, item: dict) -> bool:
        try:
            import requests  # local import: detector still runs without it for tests
        except ImportError:
            self.log.error("requests not installed; cannot push")
            return False
        files = {}
        handles = []
        try:
            for field_name in ("screenshot", "video"):
                p = item.get(field_name)
                if p and Path(p).exists():
                    fh = open(p, "rb")
                    handles.append(fh)
                    mime = "image/jpeg" if field_name == "screenshot" else "video/mp4"
                    files[field_name] = (Path(p).name, fh, mime)
            headers = {}
            if self.cfg.get("token"):
                headers["X-Token"] = self.cfg["token"]
            resp = requests.post(
                url, data={"payload": json.dumps(item["payload"], ensure_ascii=False)},
                files=files or None, headers=headers,
                verify=self.cfg.get("verify", True),
                timeout=self.cfg.get("timeout_sec", 30))
            if 200 <= resp.status_code < 300:
                self.log.info("pushed %s %s", item["payload"].get("type"),
                              item["payload"].get("event_id"))
                return True
            self.log.warning("push HTTP %s for %s", resp.status_code,
                             item["payload"].get("event_id"))
            return False
        except Exception as exc:
            self.log.warning("push failed: %s", exc)
            return False
        finally:
            for fh in handles:
                fh.close()


class HdRecorder:
    """Records the HD stream with ffmpeg stream-copy while a visit runs."""

    def __init__(self, ffmpeg_path: Path, hd_rtsp: str, tmp_dir: Path,
                 log: logging.Logger, enabled: bool = True,
                 max_duration_sec: float = 900):
        self.ffmpeg = ffmpeg_path
        self.hd_rtsp = hd_rtsp
        self.tmp_dir = tmp_dir
        self.log = log
        self.enabled = enabled
        self.max_duration_sec = max_duration_sec
        self.proc: Optional[subprocess.Popen] = None
        self.current: Optional[Path] = None

    def start(self, event_id: str) -> None:
        if not self.enabled or self.proc is not None:
            return
        if not self.ffmpeg.exists() and shutil.which(str(self.ffmpeg)) is None:
            self.log.warning("ffmpeg not found at %s; HD recording disabled", self.ffmpeg)
            self.enabled = False
            return
        self.current = self.tmp_dir / f"{event_id}.mp4"
        cmd = [str(self.ffmpeg), "-hide_banner", "-loglevel", "warning",
               "-rtsp_transport", "tcp", "-i", self.hd_rtsp,
               "-c:v", "copy", "-c:a", "aac", "-b:a", "64k", "-t", str(int(self.max_duration_sec)),
               "-movflags", "frag_keyframe+empty_moov+default_base_moof",
               "-y", str(self.current)]
        try:
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.log.info("HD recording started %s", self.current.name)
        except Exception:
            self.log.exception("failed to start ffmpeg")
            self.proc = None
            self.current = None

    def stop(self) -> Optional[Path]:
        if self.proc is None:
            return None
        proc, path = self.proc, self.current
        self.proc, self.current = None, None
        try:
            if proc.stdin:
                proc.stdin.write(b"q")
                proc.stdin.close()
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        if path and path.exists() and path.stat().st_size > 0:
            return path
        return None

    def discard(self) -> None:
        path = self.stop()
        if path:
            path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# YOLO11n ONNX
# ---------------------------------------------------------------------------

COCO_CAT = 15
COCO_PERSON = 0


class YoloDetector:
    def __init__(self, model_path: Path, input_size: int, confidence: float,
                 providers: list[str], log: logging.Logger):
        import onnxruntime as ort

        available = ort.get_available_providers()
        chosen = [p for p in providers if p in available] or ["CPUExecutionProvider"]
        self.session = ort.InferenceSession(str(model_path), providers=chosen)
        self.input_name = self.session.get_inputs()[0].name
        shape = self.session.get_inputs()[0].shape
        fixed = shape[2] if len(shape) > 2 and isinstance(shape[2], int) else None
        self.input_size = fixed or input_size
        if fixed and fixed != input_size:
            log.info("model input is fixed at %d; ignoring configured %d",
                     fixed, input_size)
        self.confidence = confidence
        self.log = log
        log.info("ONNX providers: %s", self.session.get_providers())

    def detect(self, frame) -> list[dict]:
        """Return [{class_id, confidence, box:(x1,y1,x2,y2)}] in frame pixels."""
        import cv2
        import numpy as np

        h, w = frame.shape[:2]
        size = self.input_size
        scale = min(size / w, size / h)
        nw, nh = int(round(w * scale)), int(round(h * scale))
        resized = cv2.resize(frame, (nw, nh))
        canvas = np.full((size, size, 3), 114, dtype=np.uint8)
        dx, dy = (size - nw) // 2, (size - nh) // 2
        canvas[dy:dy + nh, dx:dx + nw] = resized
        blob = canvas[:, :, ::-1].transpose(2, 0, 1).astype(np.float32) / 255.0
        blob = np.expand_dims(blob, 0)
        output = self.session.run(None, {self.input_name: blob})[0]
        preds = np.squeeze(output)
        if preds.ndim != 2:
            return []
        if preds.shape[0] < preds.shape[1]:  # (84, 8400) -> (8400, 84)
            preds = preds.T
        # Vectorized postprocess: a Python loop over ~8400 rows per
        # inference was a major CPU cost on low-power machines.
        class_scores = preds[:, 4:]
        class_ids = np.argmax(class_scores, axis=1)
        confs = class_scores[np.arange(len(preds)), class_ids]
        keep = ((class_ids == COCO_CAT) & (confs >= self.confidence)) | \
               ((class_ids == COCO_PERSON) & (confs >= 0.20))
        idx = np.nonzero(keep)[0]
        boxes, scores, classes = [], [], []
        for i in idx:
            cx, cy, bw, bh = preds[i, :4]
            boxes.append([float((cx - bw / 2 - dx) / scale),
                          float((cy - bh / 2 - dy) / scale),
                          float((cx + bw / 2 - dx) / scale),
                          float((cy + bh / 2 - dy) / scale)])
            scores.append(float(confs[i]))
            classes.append(int(class_ids[i]))
        return self._nms(boxes, scores, classes)

    @staticmethod
    def _nms(boxes, scores, classes, iou_thresh=0.45):
        order = sorted(range(len(scores)), key=lambda i: -scores[i])
        kept = []
        for i in order:
            if any(classes[i] == classes[j] and _iou(boxes[i], boxes[j]) > iou_thresh
                   for j in kept):
                continue
            kept.append(i)
        return [{"class_id": classes[i], "confidence": scores[i],
                 "box": tuple(boxes[i])} for i in kept]


def _iou(a, b) -> float:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def point_in_polygon(x: float, y: float, polygon: list[list[float]]) -> bool:
    inside = False
    n = len(polygon)
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            x_at_y = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < x_at_y:
                inside = not inside
    return inside


def detection_in_roi(det: dict, frame_w: int, frame_h: int,
                     polygon: list[list[float]]) -> bool:
    x1, y1, x2, y2 = det["box"]
    # Bottom-center is where the animal stands; fall back to box center for
    # partially occluded detections at the litter-box rim.
    for px, py in (((x1 + x2) / 2, y2), ((x1 + x2) / 2, (y1 + y2) / 2)):
        if point_in_polygon(px / frame_w, py / frame_h, polygon):
            return True
    return False


class FfmpegPipeReader:
    """Read the SD stream through an ffmpeg subprocess pipe.

    OpenCV's bundled FFmpeg spams HEVC "Could not find ref with POC" errors
    when joining mid-GOP and can stall on corrupt frames. A dedicated ffmpeg
    with discardcorrupt/ignore_err drops undecodable frames silently and
    resyncs at the next keyframe. Output is fixed-size BGR24 rawvideo.
    """

    def __init__(self, ffmpeg: Path, url: str, width: int, height: int,
                 fps: float, log: logging.Logger):
        self.width = width
        self.height = height
        self.frame_bytes = width * height * 3
        self.log = log
        cmd = [str(ffmpeg), "-hide_banner", "-loglevel", "fatal",
               "-rtsp_transport", "tcp",
               "-fflags", "+discardcorrupt", "-err_detect", "ignore_err",
               "-i", url, "-an",
               "-vf", f"fps={fps},scale={width}:{height}",
               "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        import queue as queue_module
        self._queue: Any = queue_module.Queue(maxsize=2)
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        import numpy as np
        assert self.proc.stdout is not None
        while True:
            buf = b""
            while len(buf) < self.frame_bytes:
                chunk = self.proc.stdout.read(self.frame_bytes - len(buf))
                if not chunk:
                    self._queue.put(None)
                    return
                buf += chunk
            frame = np.frombuffer(buf, dtype=np.uint8).reshape(
                (self.height, self.width, 3)).copy()
            # Drop stale frames: detection wants the newest frame only.
            while self._queue.full():
                try:
                    self._queue.get_nowait()
                except Exception:
                    break
            self._queue.put(frame)

    def read(self):
        import queue as queue_module
        try:
            frame = self._queue.get(timeout=1.0)
        except queue_module.Empty:
            return False, None
        if frame is None:
            return False, None
        return True, frame

    def release(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Main detector loop
# ---------------------------------------------------------------------------

@dataclass
class ZoneRuntime:
    name: str
    event_kind: str
    polygon: list
    detection: dict
    machine: LitterStateMachine
    store: Store
    outbox: Outbox
    stats_port: Optional[int] = None
    best_frame: Any = None
    best_conf: float = 0.0
    last_cat_frame: Any = None
    screenshot_path: Optional[Path] = None
    motion_ratio: float = 0.0
    cat_in_roi: bool = False
    person_in_roi: bool = False
    mask: Any = None
    mask_area: int = 1


class CatMonitor:
    """One stream, one YOLO pass, one or more ROI zones.

    v25 (low-power): drink+eat share the living-room stream in a single
    process instead of two processes decoding and inferring the same
    frames. Motion is computed on a quarter-size grayscale image with
    precomputed masks, inference backs off when nothing moves, and the
    debug JPEG is written at most every 2 seconds.
    """

    def __init__(self, cfg: dict, log: logging.Logger):
        self.cfg = cfg
        self.log = log
        self.zones: list[ZoneRuntime] = []
        zone_cfgs = cfg.get("zones") or [{
            "name": cfg.get("event_kind", "litter"),
            "event_kind": cfg.get("event_kind", "litter"),
            "roi_polygon": cfg["roi_polygon"],
            "detection": {},
            "storage": cfg["storage"],
            "stats_web": cfg.get("stats_web", {}),
        }]
        for zc in zone_cfgs:
            det = deep_merge(cfg["detection"], zc.get("detection", {}))
            storage = deep_merge(cfg["storage"], zc.get("storage", {}))
            store = Store(resolve_path(storage["data_dir"]))
            stats_cfg = zc.get("stats_web", {})
            self.zones.append(ZoneRuntime(
                name=zc.get("name", "zone"),
                event_kind=zc.get("event_kind", "litter"),
                polygon=zc["roi_polygon"],
                detection=det,
                machine=LitterStateMachine(StateMachineConfig(
                    entry_confirm_sec=det["entry_confirm_sec"],
                    exit_confirm_sec=det["exit_confirm_sec"],
                    merge_gap_sec=det["merge_gap_sec"],
                    long_stay_sec=det["long_stay_sec"],
                    max_visit_sec=det.get("max_visit_sec", 900),
                    defecation_min_duration_sec=det["defecation_min_duration_sec"],
                    defecation_digging_score=det["defecation_digging_score"])),
                store=store,
                outbox=Outbox(store, cfg["push"], log),
                stats_port=(int(stats_cfg["port"])
                            if stats_cfg.get("enabled") and stats_cfg.get("port")
                            else None)))
        # Back-compat aliases for the primary zone.
        self.store = self.zones[0].store
        self.outbox = self.zones[0].outbox
        self.machine = self.zones[0].machine
        self.recorder = HdRecorder(
            resolve_path(cfg["recording"]["ffmpeg_path"]),
            cfg["streams"]["hd_rtsp"], self.store.tmp_dir, log,
            enabled=cfg["recording"].get("enabled", True),
            max_duration_sec=cfg["recording"].get("max_duration_sec", 900))
        self.yolo: Optional[YoloDetector] = None
        self._stop = threading.Event()
        self._offline_since: Optional[float] = None
        self._last_cleanup = 0.0
        self._last_debug_ts = 0.0

    def stop(self) -> None:
        self._stop.set()

    # -- event side effects -------------------------------------------------
    def _payload(self, type_: str, ev: Optional[VisitEvent] = None,
                 detail: str = "") -> dict:
        payload = {
            "event_id": ev.event_id if ev else uuid.uuid4().hex,
            "type": type_,
            "timestamp": now_iso(),
            "detail": detail,
        }
        if ev:
            payload.update({
                "entry_time": now_iso(ev.entry_time),
                "confirm_time": now_iso(ev.confirm_time) if ev.confirm_time else None,
                "exit_time": now_iso(ev.exit_time) if ev.exit_time else None,
                "duration_sec": round(ev.duration_sec, 1),
                "digging_score": round(ev.digging_score, 3),
                "suspected_defecation": ev.suspected_defecation,
                "merged_returns": ev.merged_returns,
            })
        return payload

    def _save_screenshot(self, zone: ZoneRuntime, ev: VisitEvent,
                         frame=None, suffix="") -> Optional[Path]:
        if frame is None:
            frame = zone.best_frame
        if frame is None:
            return None
        import cv2

        h, w = frame.shape[:2]
        if h > 480:
            frame = cv2.resize(frame, (int(w * 480 / h), 480))
        stamp = datetime.fromtimestamp(ev.entry_time).strftime("%Y%m%d_%H%M%S")
        path = zone.store.screenshot_dir / f"{stamp}_{ev.event_id[:8]}{suffix}.jpg"
        if cv2.imwrite(str(path), frame, [cv2.IMWRITE_JPEG_QUALITY, 85]):
            return path
        return None

    def _handle_actions(self, zone: ZoneRuntime,
                        actions: list[tuple[str, VisitEvent]]) -> None:
        entry_type = {"drink": "drink_entry", "eat": "eat_entry"}.get(
            zone.event_kind, "entry")
        exit_type = {"drink": "drink_exit", "eat": "eat_exit"}.get(
            zone.event_kind, "exit")
        for name, ev in actions:
            self.log.info("[%s] state action %s event=%s",
                          zone.name, name, ev.event_id[:8])
            if name == "candidate_started":
                zone.best_frame, zone.best_conf = None, 0.0
                zone.screenshot_path = None
                if zone is self.zones[0]:
                    self.recorder.start(ev.event_id)
            elif name == "candidate_discarded":
                if zone is self.zones[0]:
                    self.recorder.discard()
            elif name == "entry_confirmed":
                zone.screenshot_path = self._save_screenshot(zone, ev)
                zone.store.upsert_visit(ev, screenshot=zone.screenshot_path)
                zone.outbox.enqueue(self._payload(entry_type, ev),
                                    screenshot=zone.screenshot_path)
            elif name == "long_stay":
                if zone.event_kind == "litter":
                    zone.outbox.enqueue(self._payload("long_stay", ev),
                                        screenshot=zone.screenshot_path)
            elif name == "exit_confirmed":
                video_path = None
                if zone is self.zones[0]:
                    recorded = self.recorder.stop()
                    if recorded and ev.suspected_defecation:
                        stamp = datetime.fromtimestamp(
                            ev.entry_time).strftime("%Y%m%d_%H%M%S")
                        video_path = (zone.store.video_dir
                                      / f"{stamp}_{ev.event_id[:8]}.mp4")
                        shutil.move(str(recorded), str(video_path))
                    elif recorded:
                        recorded.unlink(missing_ok=True)
                zone.store.upsert_visit(ev, screenshot=zone.screenshot_path,
                                        video=video_path)
                exit_shot = (self._save_screenshot(
                    zone, ev, frame=zone.last_cat_frame, suffix="_exit")
                    or zone.screenshot_path)
                zone.outbox.enqueue(self._payload(exit_type, ev),
                                    screenshot=exit_shot)
                if ev.suspected_defecation and zone.event_kind == "litter":
                    zone.outbox.enqueue(
                        self._payload("defecation_suspected", ev),
                        screenshot=zone.screenshot_path, video=video_path)
            # exit_pending / resumed need no external action

    # -- stream loop ----------------------------------------------------------
    def run(self) -> None:
        import cv2
        import numpy as np

        model_path = resolve_path(self.cfg["model"]["path"])
        if not model_path.exists():
            raise SystemExit(f"model not found: {model_path} (run install.ps1 first)")
        self.yolo = YoloDetector(
            model_path, self.cfg["model"]["input_size"],
            self.cfg["model"]["confidence"], self.cfg["model"]["providers"], self.log)
        for zone in self.zones:
            zone.outbox.start()
            if zone.stats_port:
                self._start_stats_web(zone)
        self.log.info("zones: %s", ", ".join(z.name for z in self.zones))

        sd_url = self.cfg["streams"]["sd_rtsp"]
        det_cfg = self.cfg["detection"]
        infer_interval = 1.0 / max(0.1, det_cfg["inference_fps"])
        idle_interval = float(det_cfg.get("idle_inference_interval_sec", 5.0))
        still_interval = float(det_cfg.get("still_inference_interval_sec", 1.0))
        motion_thresh = float(det_cfg["motion_ratio_threshold"])
        backoff = 2.0

        ffmpeg_path = resolve_path(
            self.cfg.get("recording", {}).get(
                "ffmpeg_path", "tools/ffmpeg/bin/ffmpeg.exe"))
        while not self._stop.is_set():
            if ffmpeg_path.exists():
                cap = FfmpegPipeReader(
                    ffmpeg_path, sd_url,
                    int(self.cfg["streams"].get("sd_width", 848)),
                    int(self.cfg["streams"].get("sd_height", 480)),
                    float(self.cfg["streams"].get("sd_fps", 5)),
                    self.log)
            else:
                cap = cv2.VideoCapture(sd_url, cv2.CAP_FFMPEG)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                if not cap.isOpened():
                    self.log.warning("cannot open SD stream; retry in %.0fs", backoff)
                    self._mark_offline()
                    self._stop.wait(backoff)
                    backoff = min(60.0, backoff * 2)
                    continue
            self.log.info("SD stream connected")
            self._mark_online()
            backoff = 2.0
            prev_small = None
            last_frame_ts = time.time()
            last_infer_ts = 0.0

            while not self._stop.is_set():
                ok, frame = cap.read()
                now = time.time()
                if not ok or frame is None:
                    if now - last_frame_ts > det_cfg["frame_timeout_sec"]:
                        self.log.warning("frame timeout; reconnecting")
                        self._mark_offline()
                        break
                    self._stop.wait(0.2)
                    continue
                last_frame_ts = now
                h, w = frame.shape[:2]

                # Motion on quarter-size gray; masks precomputed per zone.
                small = cv2.resize(frame, (w // 4, h // 4))
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                gray = cv2.GaussianBlur(gray, (5, 5), 0)
                sh, sw = gray.shape[:2]
                if prev_small is not None and prev_small.shape == gray.shape:
                    binary = cv2.threshold(
                        cv2.absdiff(gray, prev_small), 25, 255,
                        cv2.THRESH_BINARY)[1]
                    for zone in self.zones:
                        if zone.mask is None or zone.mask.shape != gray.shape:
                            mask = np.zeros((sh, sw), dtype=np.uint8)
                            pts = np.array(
                                [[int(x * sw), int(y * sh)]
                                 for x, y in zone.polygon], dtype=np.int32)
                            cv2.fillPoly(mask, [pts], 255)
                            zone.mask = mask
                            zone.mask_area = max(1, cv2.countNonZero(mask))
                        changed = cv2.countNonZero(cv2.bitwise_and(
                            binary, binary, mask=zone.mask))
                        zone.motion_ratio = changed / zone.mask_area
                prev_small = gray

                any_active = any(z.machine.state != "idle" for z in self.zones)
                any_motion = any(z.motion_ratio > motion_thresh
                                 for z in self.zones)
                if any_motion:
                    interval = infer_interval
                elif any_active:
                    interval = still_interval
                else:
                    interval = idle_interval
                if now - last_infer_ts >= interval:
                    last_infer_ts = now
                    detections = self._detect(frame, w, h)
                    for zone in self.zones:
                        zone.cat_in_roi = any(
                            d["class_id"] == COCO_CAT
                            and detection_in_roi(d, w, h, zone.polygon)
                            for d in detections)
                        zone.person_in_roi = any(
                            d["class_id"] == COCO_PERSON
                            and detection_in_roi(d, w, h, zone.polygon)
                            for d in detections)
                        for d in detections:
                            if (d["class_id"] == COCO_CAT
                                    and detection_in_roi(d, w, h, zone.polygon)
                                    and d["confidence"] > zone.best_conf):
                                zone.best_conf = d["confidence"]
                                zone.best_frame = frame.copy()
                        if zone.cat_in_roi:
                            zone.last_cat_frame = frame.copy()
                        digging = min(1.0, zone.motion_ratio / 0.03)
                        actions = zone.machine.update(
                            now, zone.cat_in_roi, zone.person_in_roi, digging)
                        if actions:
                            self._handle_actions(zone, actions)
                    if now - self._last_debug_ts >= 2.0:
                        self._last_debug_ts = now
                        self._write_debug_frame(frame, detections)

                if now - self._last_cleanup > 3600:
                    self._last_cleanup = now
                    for zone in self.zones:
                        zone.store.cleanup(
                            self.cfg["storage"]["screenshot_retention_days"],
                            self.cfg["storage"]["video_retention_days"],
                            self.log)
            cap.release()

        self.recorder.discard()
        for zone in self.zones:
            zone.outbox.stop()
        self.log.info("monitor stopped")

    def _detect(self, frame, w: int, h: int) -> list[dict]:
        """Single YOLO pass; multi-zone configs crop to the union of zones
        so a small cat at the bowls stays large enough to detect."""
        if self.cfg["detection"].get("crop_inference"):
            xs = [pt[0] for z in self.zones for pt in z.polygon]
            ys = [pt[1] for z in self.zones for pt in z.polygon]
            cx1 = max(0, int((min(xs) - 0.08) * w))
            cx2 = min(w, int((max(xs) + 0.08) * w))
            cy1 = max(0, int((min(ys) - 0.08) * h))
            cy2 = min(h, int((max(ys) + 0.08) * h))
            detections = self.yolo.detect(frame[cy1:cy2, cx1:cx2])
            for d in detections:
                bx1, by1, bx2, by2 = d["box"]
                d["box"] = (bx1 + cx1, by1 + cy1, bx2 + cx1, by2 + cy1)
            return detections
        return self.yolo.detect(frame)

    def _write_debug_frame(self, frame, detections) -> None:
        """Annotated latest frame for ROI/detection calibration (stats page).
        Written into every zone dir so each stats page shows the same frame
        with all zone boxes."""
        try:
            import cv2
            import numpy as np
            img = frame.copy()
            h, w = img.shape[:2]
            for zone in self.zones:
                pts = np.array([[int(x * w), int(y * h)]
                                for x, y in zone.polygon], dtype=np.int32)
                cv2.polylines(img, [pts], True, (0, 255, 255), 2)
                cv2.putText(img, zone.name, (int(pts[0][0]), max(18, int(pts[0][1]) - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
            for d in detections:
                x1, y1, x2, y2 = (int(v) for v in d["box"])
                is_cat = d["class_id"] == COCO_CAT
                color = (0, 255, 0) if is_cat else (0, 0, 255)
                label = f"{'cat' if is_cat else 'person'} {d['confidence']:.2f}"
                cv2.rectangle(img, (x1, y1), (x2, y2), color, 2)
                cv2.putText(img, label, (x1, max(18, y1 - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
            stamp = datetime.now().strftime("%H:%M:%S")
            states = " ".join(
                f"{z.name}={z.machine.state}{' CAT' if z.cat_in_roi else ''}"
                for z in self.zones)
            cv2.putText(img, f"{stamp} {states}", (10, 24),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
            for zone in self.zones:
                tmp = zone.store.data_dir / "debug_latest.tmp.jpg"
                final = zone.store.data_dir / "debug_latest.jpg"
                if cv2.imwrite(str(tmp), img, [cv2.IMWRITE_JPEG_QUALITY, 85]):
                    tmp.replace(final)
        except Exception:
            pass  # debug frame must never break detection

    def _mark_offline(self) -> None:
        # Local record only: offline/online pushes were rejected by the
        # receiver (HTTP 400) and retried forever, wasting CPU and log space.
        if self._offline_since is None:
            self._offline_since = time.time()
            self.store.system_event("offline")

    def _mark_online(self) -> None:
        if self._offline_since is not None:
            start = self._offline_since
            self._offline_since = None
            self.store.offline_period(start, time.time())
            self.store.system_event("online")

    def _start_stats_web(self, zone: ZoneRuntime) -> None:
        try:
            import stats as stats_module
            stats_module.serve_in_thread(
                zone.store.db_path, "127.0.0.1", zone.stats_port, self.log)
        except Exception:
            self.log.exception("stats web failed to start for %s", zone.name)


def setup_logging(data_dir: Path) -> logging.Logger:
    data_dir.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("cat-monitor")
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(
        data_dir / "detector.log", maxBytes=5 * 1024 * 1024, backupCount=5,
        encoding="utf-8")
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    log.handlers = [file_handler, stream_handler]
    return log


def main() -> int:
    parser = argparse.ArgumentParser(description="Cat litter-box monitor")
    parser.add_argument("--config", default=str(BASE_DIR / "config.json"))
    parser.add_argument("--push-config", default="",
                        help="reuse push url/token from this existing config")
    args = parser.parse_args()
    cfg = load_config(Path(args.config))
    if args.push_config:
        push_cfg = load_config(Path(args.push_config))
        cfg["push"] = push_cfg["push"]
    log = setup_logging(resolve_path(cfg["storage"]["data_dir"]))
    monitor = CatMonitor(cfg, log)

    def _signal_handler(signum, frame):  # noqa: ARG001
        log.info("signal %s received; stopping", signum)
        monitor.stop()

    signal.signal(signal.SIGINT, _signal_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _signal_handler)
    monitor.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
