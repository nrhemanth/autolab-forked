"""USB webcam control for per-well photo capture, ported from the real Mara
repo's characterize/tsubame_camera_scan.py. Opens a device directly by index
via OpenCV, so the Windows Camera app doesn't need to be running.

Meant to be opened once per worker process (see TsubameActivities.connect())
and reused across every film in a run, matching this package's other
hardware wrappers.
"""

from __future__ import annotations

import threading

import cv2

DEFAULT_CAMERA_INDEX = 0
WARMUP_SECONDS = 1.0  # let the grabber thread get a first frame + exposure settle before capturing

# Windows backends to try in order - DSHOW can refuse to open some USB cameras
# by plain index ("backend is generally available but can't be used to
# capture by index") even though the same device works fine under MSMF, or
# vice versa depending on the camera's drivers. Try both before giving up.
_CANDIDATE_BACKENDS = (cv2.CAP_MSMF, cv2.CAP_DSHOW, cv2.CAP_ANY)


def open_camera(camera_index: int = DEFAULT_CAMERA_INDEX) -> cv2.VideoCapture:
    for backend in _CANDIDATE_BACKENDS:
        camera = cv2.VideoCapture(camera_index, backend)
        if camera.isOpened():
            return camera
        camera.release()
    raise RuntimeError(
        f"Could not open camera at index {camera_index} with any backend "
        f"(tried MSMF, DSHOW, ANY) - check the camera index and that no other "
        f"app (e.g. Windows Camera) is holding the device open."
    )


def apply_zoom(camera: cv2.VideoCapture, zoom: float) -> None:
    """Best-effort CAP_PROP_ZOOM set; prints whether the camera reflected it back."""
    before = camera.get(cv2.CAP_PROP_ZOOM)
    camera.set(cv2.CAP_PROP_ZOOM, zoom)
    after = camera.get(cv2.CAP_PROP_ZOOM)
    if after != zoom:
        print(
            f"Warning: requested zoom={zoom}, camera reports {after} "
            f"(was {before}) - this camera may not support a zoom control, "
            f"or clamps to a different range than requested."
        )


class LiveFrameGrabber:
    """Continuously reads frames from `camera` on a background thread, so a
    capture always gets whatever's most current.

    A synchronous gantry move blocks the main thread for the whole physical
    move - camera.read() never gets called during that window, so frames
    pile up unread in the driver's buffer. A fixed post-arrival "flush for N
    seconds" can't reliably outrun that backlog (worst case is the very
    first well, which also eats the Tsubame connection's reset delay before
    any move even starts) - it's guessing a constant against an unknown
    backlog depth. Reading continuously in the background sidesteps the
    problem entirely: there's never a backlog to catch up on, because
    something is always draining the camera even while the main thread is
    stuck waiting on the gantry.
    """

    def __init__(self, camera: cv2.VideoCapture):
        self._camera = camera
        self._lock = threading.Lock()
        self._frame = None
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while self._running:
            ok, frame = self._camera.read()
            if ok:
                with self._lock:
                    self._frame = frame

    def latest(self):
        with self._lock:
            if self._frame is None:
                raise RuntimeError("No frame captured yet")
            return self._frame.copy()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
