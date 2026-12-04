"""A bounded replay window of observations and sampled client images."""

from collections import deque
from datetime import datetime
import json

import cv2

from ..common import SECOND


class InstantReplay:
    MAX_IMAGE_BYTES = 256 * 1024 * 1024

    def __init__(self, root, writer):
        self.root = root
        self.writer = writer
        self.events = deque()
        self.frames = deque()
        self.image_bytes = 0
        self.pending = deque()
        self.last_image = None

    def trim(self, now):
        cutoff = now - 20 * SECOND
        while self.events and self.events[0][0] < cutoff:
            self.events.popleft()
        while self.frames and self.frames[0][0] < cutoff:
            self.drop_image()
        while self.pending and self.pending[0].done():
            self.pending.popleft().result()

    def drop_image(self):
        _, _, png, jpg = self.frames.popleft()
        self.image_bytes -= png.nbytes + jpg.nbytes

    def image(self, observer, seq, stamp, pixels, canvas, result, force):
        if pixels is None or (not force and self.last_image is not None
                              and stamp - self.last_image < SECOND // 10):
            return
        try:
            source = observer.resize(pixels)
        except ValueError:
            source = pixels
        ok, png = cv2.imencode(".png", source, [cv2.IMWRITE_PNG_COMPRESSION, 1])
        if not ok:
            raise RuntimeError("Could not encode replay client image.")
        review = observer.annotate(canvas, result) if canvas is not None else source
        ok, jpg = cv2.imencode(".jpg", review, [cv2.IMWRITE_JPEG_QUALITY, 88])
        if not ok:
            raise RuntimeError("Could not encode replay overlay.")
        self.frames.append((stamp, seq, png, jpg))
        self.image_bytes += png.nbytes + jpg.nbytes
        while self.image_bytes > self.MAX_IMAGE_BYTES:
            self.drop_image()
        self.last_image = stamp

    def save(self, now, reason):
        self.trim(now)
        if not self.frames:
            print("No recent client images to save.", flush=True)
            return
        # Bound queued snapshots even if saves are requested faster than disk I/O.
        if len(self.pending) >= 2:
            self.pending.popleft().result()
        folder = self.root / datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        self.pending.append(self.writer.submit(self.write, folder, reason, self.header,
                                               list(self.events), list(self.frames)))

    @staticmethod
    def write(folder, reason, header, events, frames):
        staging = folder.with_suffix(".partial")
        staging.mkdir(parents=True)
        with (staging / "events.jsonl").open("x", encoding="utf-8") as stream:
            def emit(row):
                stream.write(json.dumps(row, allow_nan=False) + "\n")
            emit(dict(header, trigger=reason))
            for _, row in events:
                emit(row)
            for stamp, seq, png, jpg in frames:
                client, review = f"{seq:06d}-client.png", f"{seq:06d}-guardian.jpg"
                png.tofile(staging / client)
                jpg.tofile(staging / review)
                emit(dict(event="sample", seq=seq, rendered_ns=stamp, area="review",
                          path=review, client_path=client))
            emit(dict(event="result", status="recorded", trigger=reason, images=len(frames)))
        staging.rename(folder)
        print(f"Replay saved ({reason}): {folder.resolve()}", flush=True)
