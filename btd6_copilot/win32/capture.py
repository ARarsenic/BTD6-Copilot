"""HWND-targeted WGC with a one-frame handoff to the experiment."""

from dataclasses import dataclass
from threading import Condition
from time import perf_counter_ns

from .window import Geometry, client_crop


@dataclass
class Frame:
    seq: int
    rendered_ns: int
    arrived_ns: int
    pixels: object
    geometry: Geometry
    geometry_version: int
    foreground: int | None
    crop: tuple[int, int, int, int] | None

    def client_pixels(self):
        if self.crop is None:
            return None
        x0, y0, x1, y1 = self.crop
        return self.pixels[y0:y1, x0:x1, :3]


class Capture:
    def __init__(self, windows, identity):
        from windows_capture import WindowsCapture

        self.windows = windows
        self.identity = identity
        self.updated = Condition()
        self.latest = None
        self.closed = False
        self.failure = None
        self.seq = 0
        self.geometry_version = 0
        self.geometry_key = None
        self.source = WindowsCapture(window_hwnd=identity.hwnd, cursor_capture=False)

        @self.source.event
        def on_frame_arrived(native, control):
            try:
                self.receive(native)
            except Exception as error:
                with self.updated:
                    self.failure = error
                    self.updated.notify_all()
                control.stop()

        @self.source.event
        def on_closed():
            with self.updated:
                self.closed = True
                self.updated.notify_all()

    def receive(self, native):
        arrived = perf_counter_ns()
        geometry = self.windows.geometry(self.identity.hwnd)
        foreground = self.windows.foreground()
        key = (geometry, native.width, native.height)
        if self.geometry_key != key:
            self.geometry_version += 1
            self.geometry_key = key
        self.seq += 1
        crop = client_crop(native.width, native.height, geometry)
        frame = Frame(
            self.seq, native.timespan * 100, arrived, native.frame_buffer.copy(),
            geometry, self.geometry_version, foreground, crop,
        )
        with self.updated:
            self.latest = frame
            self.updated.notify_all()

    def __enter__(self):
        self.control = self.source.start_free_threaded()
        return self

    def __exit__(self, *_):
        if not self.control.is_finished():
            self.control.stop()
        self.control.wait()

    def next(self, after, timeout=0.1):
        with self.updated:
            self.updated.wait_for(
                lambda: self.failure or self.closed or (self.latest and self.latest.seq > after),
                timeout,
            )
            if self.failure:
                raise RuntimeError(f"WGC callback: {self.failure}") from self.failure
            if self.closed or self.control.is_finished():
                raise RuntimeError("WGC session closed. Select the game HWND again.")
            if self.latest and self.latest.seq > after:
                return self.latest
            return None
