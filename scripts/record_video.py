"""Lightweight background MP4 recorder for RUA cameras (non-blocking, 429-safe)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time
from typing import Dict, Iterable, Optional, Tuple

import cv2
import numpy as np


def _decode_jpeg(data: bytes) -> Optional[np.ndarray]:
    if not data or not data.startswith(b"\xff\xd8"):
        return None
    arr = np.frombuffer(data, dtype=np.uint8)
    return cv2.imdecode(arr, cv2.IMREAD_COLOR)


def _open_writer(path: Path, size_wh: Tuple[int, int], fps: float) -> Tuple[cv2.VideoWriter, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    for codec in ("mp4v", "avc1"):
        fourcc = cv2.VideoWriter_fourcc(*codec)
        writer = cv2.VideoWriter(str(path), fourcc, fps, size_wh)
        if writer.isOpened():
            return writer, codec
        writer.release()
    raise RuntimeError(f"Could not open VideoWriter for {path}")


class CameraRecorder:
    """Poll one or more RUA cameras in a background thread and write MP4 files."""

    def __init__(
        self,
        sdk,
        robot_id: str,
        out_dir: Path | str,
        cameras: Iterable[str] = ("overhead", "wormeye", "host2_arm23_wrist"),
        *,
        fps: float = 4.0,
        interval_s: float = 0.28,
    ) -> None:
        self.sdk = sdk
        self.robot_id = robot_id
        self.out_dir = Path(out_dir)
        self.cameras = tuple(cameras)
        self.fps = float(fps)
        self.interval_s = float(interval_s)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._writers: Dict[str, cv2.VideoWriter] = {}
        self._sizes: Dict[str, Tuple[int, int]] = {}
        self.counts: Dict[str, int] = {c: 0 for c in self.cameras}
        self.errors: Dict[str, int] = {c: 0 for c in self.cameras}
        self.last_frames: Dict[str, bytes] = {}
        self._backoff_s = 0.0
        self._started_at = 0.0

    def start(self) -> "CameraRecorder":
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        self._started_at = time.monotonic()
        self._thread = threading.Thread(target=self._loop, name="rua-recorder", daemon=True)
        self._thread.start()
        return self

    def _fetch_one(self, cam: str) -> Tuple[str, Optional[bytes], Optional[Exception]]:
        try:
            jpg, _ts = self.sdk.get_camera_jpeg(self.robot_id, cam)
            return cam, jpg, None
        except Exception as exc:
            return cam, None, exc

    def _loop(self) -> None:
        with ThreadPoolExecutor(max_workers=len(self.cameras), thread_name_prefix="rec-cam") as pool:
            while not self._stop.is_set():
                t0 = time.monotonic()
                hit_429 = False
                futures = [pool.submit(self._fetch_one, c) for c in self.cameras]
                for fut in futures:
                    cam, jpg, exc = fut.result()
                    if exc is not None:
                        self.errors[cam] += 1
                        status = getattr(exc, "status", None)
                        if status == 429 or "429" in str(exc) or "Too Many Requests" in str(exc):
                            hit_429 = True
                        continue
                    if not jpg:
                        continue
                    img = _decode_jpeg(jpg)
                    if img is None:
                        continue
                    self.last_frames[cam] = jpg
                    h, w = img.shape[:2]
                    if cam not in self._writers:
                        writer, _codec = _open_writer(self.out_dir / f"{cam}.mp4", (w, h), self.fps)
                        self._writers[cam] = writer
                        self._sizes[cam] = (w, h)
                    if (w, h) != self._sizes[cam]:
                        img = cv2.resize(img, self._sizes[cam])
                    self._writers[cam].write(img)
                    self.counts[cam] += 1

                if hit_429:
                    self._backoff_s = min(2.0, max(0.4, self._backoff_s * 1.5))
                else:
                    self._backoff_s = max(0.0, self._backoff_s * 0.7 - 0.05)

                elapsed = time.monotonic() - t0
                wait_s = max(0.05, self.interval_s + self._backoff_s - elapsed)
                self._stop.wait(wait_s)

    def stop(self) -> Dict[str, int]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        for writer in self._writers.values():
            try:
                writer.release()
            except Exception:
                pass
        self._writers.clear()
        return dict(self.counts)

    def __enter__(self) -> "CameraRecorder":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
