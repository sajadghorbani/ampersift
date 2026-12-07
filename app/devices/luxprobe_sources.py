"""The frame sources of LuxProbe that need something outside numpy: a camera through Qt Multimedia, a camera or video through OpenCV,
picture files. Importing this module registers them in ``luxprobe.sources``; Qt and OpenCV are only imported when a source is opened.

A camera is never opened to find out what is there: ``QtCameraSource.enumerate`` asks Qt for the list of video inputs, which does not
start any of them, and OpenCV cameras are listed only by the index the user gives.

Not exercised against a real camera in this project's tests (there is none on the test machine): the Qt camera path is tested up to the
conversion of a picture, the OpenCV path against a stand-in module.
"""
from __future__ import annotations

import importlib.util
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..luxprobe.sources import Frame, FrameSource, SourceError, register_source

BACKENDS = ("qt", "opencv", "file")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp")
VIDEO_SUFFIXES = (".mp4", ".avi", ".mov", ".mkv", ".wmv", ".m4v", ".webm")
OPEN_TIMEOUT_S = 10.0


def qimage_to_rgb(img) -> np.ndarray:
    """``uint8`` RGB ``(h, w, 3)`` copy of a ``QImage`` (any format)."""
    from PyQt6.QtGui import QImage
    img = img.convertToFormat(QImage.Format.Format_RGB888)
    w, h, stride = img.width(), img.height(), img.bytesPerLine()
    ptr = img.constBits()
    ptr.setsize(h * stride)
    return np.frombuffer(ptr, np.uint8).reshape(h, stride)[:, :w * 3].reshape(h, w, 3).copy()


def read_picture(path: Path) -> np.ndarray:
    """A picture file as ``uint8`` RGB (read with Qt)."""
    from PyQt6.QtGui import QImage
    img = QImage(str(path))
    if img.isNull():
        raise SourceError(f"cannot read the picture {path}", hint="Use a PNG, JPEG or BMP file.")
    return qimage_to_rgb(img)


# ------------------------------------------------------------------------------------------------------------------ Qt camera
_BRIDGE = None


def _bridge_class():
    """The Qt object that runs the camera in the GUI thread (made on first use: Qt is not imported before)."""
    global _BRIDGE
    if _BRIDGE is not None:
        return _BRIDGE
    from PyQt6 import QtCore
    from PyQt6.QtMultimedia import QCamera, QMediaCaptureSession, QMediaDevices, QVideoSink

    class CameraBridge(QtCore.QObject):
        """Lives in the GUI thread: Qt cameras must be driven there. ``start`` / ``stop`` are called by the worker through a blocking queued call."""

        def __init__(self, owner: "QtCameraSource") -> None:
            super().__init__()
            self.owner = owner
            self.camera = self.session = self.sink = None

        @QtCore.pyqtSlot()
        def start(self) -> None:
            o = self.owner
            try:
                devices = list(QMediaDevices.videoInputs())
                if not devices:
                    raise SourceError("no camera was found", hint="Plug a camera in (and allow this application to use it in the system's privacy settings).")
                want = str(o.options.get("camera", "") or "")
                pick = next((d for d in devices if bytes(d.id()).decode("utf-8", "replace") == want or d.description() == want), None) if want else devices[0]
                if pick is None:
                    names = ", ".join(d.description() for d in devices)
                    raise SourceError(f"the camera {want!r} was not found", hint=f"The cameras are: {names}.")
                self.camera = QCamera(pick)
                self._choose_format(pick)
                self._controls()
                self.session = QMediaCaptureSession()
                self.session.setCamera(self.camera)
                self.sink = QVideoSink()
                self.session.setVideoSink(self.sink)
                self.sink.videoFrameChanged.connect(self.on_frame)
                self.camera.errorOccurred.connect(self.on_error)
                o.info = {"camera": pick.description()}
                self.camera.start()
            except SourceError as exc:
                o._fail(exc)
            except Exception as exc:                                       # (whatever the platform's multimedia backend raises)
                o._fail(SourceError(f"cannot start the camera: {exc}", hint="Check that no other program is using it."))

        def _choose_format(self, device) -> None:
            w, h, fps = int(self.owner.options.get("width", 0) or 0), int(self.owner.options.get("height", 0) or 0), float(self.owner.options.get("fps", 0) or 0)
            if not (w or h or fps):
                return
            best, score = None, None
            for f in device.videoFormats():
                res = f.resolution()
                s = (abs(res.width() - w) + abs(res.height() - h) if (w and h) else 0, abs(f.maxFrameRate() - fps) if fps else 0)
                if score is None or s < score:
                    best, score = f, s
            if best is not None:
                self.camera.setCameraFormat(best)

        def _controls(self) -> None:
            o = self.owner.options
            if not o.get("lock_exposure"):
                return
            try:
                if self.camera.isExposureModeSupported(QCamera.ExposureMode.ExposureManual):
                    self.camera.setExposureMode(QCamera.ExposureMode.ExposureManual)
                    if float(o.get("exposure", 0) or 0) > 0:
                        self.camera.setManualExposureTime(float(o["exposure"]) / 1000.0)
                if self.camera.isWhiteBalanceModeSupported(QCamera.WhiteBalanceMode.WhiteBalanceManual):
                    self.camera.setWhiteBalanceMode(QCamera.WhiteBalanceMode.WhiteBalanceManual)
            except Exception:                                              # (not every camera has these controls)
                pass

        def on_frame(self, frame) -> None:
            if not frame.isValid():
                return
            img = frame.toImage()
            if not img.isNull():
                self.owner._deliver(qimage_to_rgb(img))

        def on_error(self, _error, text: str) -> None:
            self.owner._fail(SourceError(f"the camera reported an error: {text}", hint="Unplug it and plug it in again, or close other programs using it."))

        @QtCore.pyqtSlot()
        def stop(self) -> None:
            try:
                if self.camera is not None:
                    self.camera.stop()
                if self.sink is not None:
                    self.sink.videoFrameChanged.disconnect(self.on_frame)
            except Exception:
                pass
            self.camera = self.session = self.sink = None

    _BRIDGE = CameraBridge
    return _BRIDGE


@register_source
class QtCameraSource(FrameSource):
    """A camera through Qt Multimedia (no extra package). Needs the running application: the camera lives in its GUI thread."""
    kind = "qt"
    label = "Camera (Qt)"

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self._cond = threading.Condition()
        self._frame: Optional[np.ndarray] = None
        self._seq = 0
        self._given = 0
        self._error: Optional[SourceError] = None
        self._bridge = None
        self._size: Optional[Tuple[int, int]] = None

    @classmethod
    def availability(cls) -> Tuple[bool, str]:
        if importlib.util.find_spec("PyQt6.QtMultimedia") is None:
            return False, "Qt Multimedia is not installed with PyQt6"
        return True, ""

    @classmethod
    def enumerate(cls) -> List[Dict[str, Any]]:
        try:
            from PyQt6.QtMultimedia import QMediaDevices
            return [{"id": bytes(d.id()).decode("utf-8", "replace"), "name": d.description()} for d in QMediaDevices.videoInputs()]
        except Exception:
            return []

    # ---- called from the GUI thread by the bridge
    def _deliver(self, rgb: np.ndarray) -> None:
        with self._cond:
            self._frame, self._size = rgb, (rgb.shape[1], rgb.shape[0])
            self._seq += 1
            self._cond.notify_all()

    def _fail(self, exc: SourceError) -> None:
        with self._cond:
            self._error = exc
            self._cond.notify_all()

    # ---- called from the worker thread
    def open(self) -> None:
        from PyQt6 import QtCore, QtWidgets
        app = QtWidgets.QApplication.instance()
        if app is None:
            raise SourceError("the Qt camera needs the running application", hint="Use the OpenCV backend in a program without a window.")
        self._error, self._frame, self._seq, self._given = None, None, 0, 0
        self._bridge = _bridge_class()(self)
        if QtCore.QThread.currentThread() is app.thread():
            self._bridge.start()
        else:
            self._bridge.moveToThread(app.thread())
            QtCore.QMetaObject.invokeMethod(self._bridge, "start", QtCore.Qt.ConnectionType.BlockingQueuedConnection)
        with self._cond:
            if not self._cond.wait_for(lambda: self._error is not None or self._seq > 0, OPEN_TIMEOUT_S):
                raise SourceError("the camera did not deliver a picture", hint="Check that it works in another program, and that nothing else is using it.")
            if self._error is not None:
                raise self._error

    def read(self, timeout: float = 0.5) -> Optional[Frame]:
        with self._cond:
            if self._error is not None:
                raise self._error
            if self._seq == self._given:
                self._cond.wait_for(lambda: self._seq != self._given or self._error is not None, timeout)
            if self._error is not None:
                raise self._error
            if self._seq == self._given or self._frame is None:
                return None
            self._given = self._seq
            return Frame(self._frame, time.monotonic_ns(), self._seq)

    def close(self) -> None:
        bridge, self._bridge = self._bridge, None
        if bridge is None:
            return
        from PyQt6 import QtCore, QtWidgets
        app = QtWidgets.QApplication.instance()
        if app is not None and QtCore.QThread.currentThread() is not app.thread():
            QtCore.QMetaObject.invokeMethod(bridge, "stop", QtCore.Qt.ConnectionType.BlockingQueuedConnection)
        else:
            bridge.stop()
        bridge.deleteLater()

    @property
    def size(self) -> Optional[Tuple[int, int]]:
        return self._size


# --------------------------------------------------------------------------------------------------------------------- OpenCV
@register_source
class OpenCvSource(FrameSource):
    """A camera, a network stream or a video file through OpenCV (``cv2.VideoCapture``); the package must be installed (``pip install
    opencv-python-headless``). ``camera`` is a device index, a stream address or a path; empty is the first camera."""
    kind = "opencv"
    label = "Camera (OpenCV)"

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self._cap = None
        self._cv2 = None
        self._size: Optional[Tuple[int, int]] = None
        self._file = False
        self._next = 0.0

    @classmethod
    def availability(cls) -> Tuple[bool, str]:
        return (True, "") if importlib.util.find_spec("cv2") is not None else (False, "install opencv-python-headless")

    def open(self) -> None:
        try:
            import cv2                                                      # type: ignore[import-not-found]
        except ImportError:
            raise SourceError("OpenCV is not installed", hint="pip install opencv-python-headless, or use the Qt camera.") from None
        self._cv2 = cv2
        target: Any = str(self.options.get("camera", "") or "0")
        self._file = bool(target) and not target.isdigit() and "://" not in target
        if target.isdigit():
            target = int(target)
        cap = cv2.VideoCapture(target, cv2.CAP_DSHOW) if (sys.platform == "win32" and isinstance(target, int)) else cv2.VideoCapture(target)
        if not cap.isOpened():
            raise SourceError(f"cannot open {target!r}", hint="Check the index or the address, and that no other program is using the camera.")
        w, h, fps = int(self.options.get("width", 0) or 0), int(self.options.get("height", 0) or 0), float(self.options.get("fps", 0) or 0)
        if w:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
        if h:
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        if fps:
            cap.set(cv2.CAP_PROP_FPS, fps)
        if self.options.get("lock_exposure"):
            cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25)                       # (0.25 is "manual" for most backends)
            if float(self.options.get("exposure", 0) or 0) > 0:
                cap.set(cv2.CAP_PROP_EXPOSURE, float(self.options["exposure"]))
        self._cap = cap
        self.info = {"camera": str(target)}
        self._next = time.monotonic()

    def read(self, timeout: float = 0.5) -> Optional[Frame]:
        if self._cap is None:
            raise SourceError("the source is not open")
        if self._file:                                                      # a video file is played at its own rate, and starts again at its end
            rate = self._cap.get(self._cv2.CAP_PROP_FPS) or 25.0
            wait = self._next - time.monotonic()
            if wait > timeout:
                time.sleep(timeout)
                return None
            if wait > 0:
                time.sleep(wait)
            self._next = max(self._next + 1.0 / rate, time.monotonic())
        ok, bgr = self._cap.read()
        if not ok and self._file:
            self._cap.set(self._cv2.CAP_PROP_POS_FRAMES, 0)
            ok, bgr = self._cap.read()
        if not ok:
            raise SourceError("the camera stopped delivering pictures", hint="Check the cable, and that no other program has taken the camera.")
        rgb = np.ascontiguousarray(bgr[:, :, ::-1])
        self._size = (rgb.shape[1], rgb.shape[0])
        return Frame(rgb, time.monotonic_ns(), 0)

    def close(self) -> None:
        cap, self._cap = self._cap, None
        if cap is not None:
            cap.release()

    @property
    def size(self) -> Optional[Tuple[int, int]]:
        return self._size


# ------------------------------------------------------------------------------------------------------------------------- files
@register_source
class FileSource(FrameSource):
    """A picture (shown again and again), a folder of pictures (shown in turn) or a video file (needs OpenCV): to define a LuxProbe's regions
    on a photograph, or to read a recording. ``fps`` is how often the next picture is offered (default 5)."""
    kind = "file"
    label = "Picture or video file"

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self._images: List[np.ndarray] = []
        self._video: Optional[OpenCvSource] = None
        self._i = 0
        self._seq = 0
        self._next = 0.0
        self._rate = float(options.get("fps", 0) or 0) or 5.0

    def open(self) -> None:
        path = Path(str(self.options.get("camera", "")))
        if not path.exists():
            raise SourceError(f"{path} does not exist", hint="Give the path of a picture, a folder of pictures or a video file.")
        if path.is_file() and path.suffix.lower() in VIDEO_SUFFIXES:
            self._video = OpenCvSource(camera=str(path))
            self._video.open()
            self.info = {"camera": path.name}
            return
        files = [path] if path.is_file() else sorted(p for p in path.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
        if not files:
            raise SourceError(f"{path} has no pictures in it", hint="Use PNG, JPEG or BMP files.")
        self._images = [read_picture(p) for p in files]
        self.info = {"camera": path.name if path.is_file() else f"{path.name} ({len(files)} pictures)"}
        self._i, self._seq, self._next = 0, 0, time.monotonic()

    def read(self, timeout: float = 0.5) -> Optional[Frame]:
        if self._video is not None:
            return self._video.read(timeout)
        wait = self._next - time.monotonic()
        if wait > timeout:
            time.sleep(timeout)
            return None
        if wait > 0:
            time.sleep(wait)
        self._next = max(self._next + 1.0 / self._rate, time.monotonic())
        img = self._images[self._i % len(self._images)]
        self._i += 1
        self._seq += 1
        return Frame(img, time.monotonic_ns(), self._seq)

    def close(self) -> None:
        if self._video is not None:
            self._video.close()
            self._video = None

    @property
    def size(self) -> Optional[Tuple[int, int]]:
        if self._video is not None:
            return self._video.size
        img = self._images[0] if self._images else None
        return None if img is None else (img.shape[1], img.shape[0])
