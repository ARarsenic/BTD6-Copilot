"""Guardian observation logs and saved review frames."""

from collections import deque
import json
from time import perf_counter_ns

import cv2

from ..common import SECOND
from .instant import InstantReplay


class ObservationLog:
    def __init__(self, args, stream, raw_writer, on_event=None):
        self.on_event = on_event
        self.directory = args.out
        self.stream = stream
        self.previous_status = None
        self.buffer = deque(maxlen=10)
        self.clip_end_ns = 0
        self.clips = 0
        self.offline = args.recording is not None
        self.quiet = args.quiet
        self.save_raw = args.save_raw
        self.raw_writer = raw_writer
        self.instant = InstantReplay(args.out, raw_writer) if args.instant_replay else None
        self.pause_confirmed = False
        self.pending_raw = deque()
        self.last_sound_ns = 0
        self.last_review_ns = 0
        self.last_saved_seq = -1
        self.saved_count = 0
        self.raw_count = 0
        self.raw_skipped = 0
        self.log("run", schema=1, command="guardian", source=str(args.recording or "WGC"),
                 config=str(args.config), speed=args.speed, enable_input=args.enable_input,
                 focus_on_warning=args.focus_on_warning, auto_sl=args.auto_sl, always_on=args.always_on)

    def log(self, event, **values):
        if self.on_event is not None:
            self.on_event(event, values)
        if event == "action_result" and values.get("action") == "pause":
            self.pause_confirmed = values["status"] == "confirmed"
        if self.instant:
            row = {"event": event, **values}
            if event == "run":
                self.instant.header = row
            else:
                now = perf_counter_ns()
                self.instant.events.append((now, row))
                self.instant.trim(now)
            return
        self.stream.write(json.dumps({"event": event, **values}, allow_nan=False) + "\n")

    @staticmethod
    def write_png(path, pixels):
        ok, png = cv2.imencode(".png", pixels, [cv2.IMWRITE_PNG_COMPRESSION, 1])
        if not ok:
            raise RuntimeError("Could not encode Guardian client frame.")
        png.tofile(path)

    def save(self, seq, rendered_ns, jpeg, pixels=None):
        if seq <= self.last_saved_seq or self.saved_count >= 600:
            return
        name = f"{seq:06d}-guardian.jpg"
        jpeg.tofile(self.directory / name)
        source = {}
        if pixels is not None:
            while self.pending_raw and self.pending_raw[0].done():
                self.pending_raw.popleft().result()
            client_name = f"{seq:06d}-client.png"
            if self.offline:
                self.write_png(self.directory / client_name, pixels)
            elif len(self.pending_raw) < 4:
                self.pending_raw.append(self.raw_writer.submit(self.write_png, self.directory / client_name, pixels))
            else:
                client_name = None
                self.raw_skipped += 1
            if client_name:
                source["client_path"] = client_name
                self.raw_count += 1
        self.log("sample", seq=seq, rendered_ns=rendered_ns, path=name, area="review", **source)
        self.last_saved_seq = seq
        self.saved_count += 1

    def frame(self, observer, seq, rendered_ns, result, canvas, save_review, age_ms=None, pixels=None):
        status = result["status"]
        self.log("observation", seq=seq, rendered_ns=rendered_ns, age_ms=age_ms, **result)
        new_status = status != self.previous_status
        self.previous_status = status
        risk = status in ("warning", "urgent")
        if new_status:
            print(f"{seq}: {status} - {result['reason']}", flush=True)
            if risk:
                self.log("risk", seq=seq, rendered_ns=rendered_ns, status=status,
                         reason=result["reason"], eta_s=min((row["eta_s"] for row in result["tracks"]
                                    if row["risk"] == status and row["eta_s"] is not None), default=None))
                if not self.offline and not self.quiet and rendered_ns - self.last_sound_ns >= SECOND // 2:
                    import winsound

                    self.last_sound_ns = rendered_ns
                    try:
                        alias = "SystemHand" if status == "urgent" else "SystemExclamation"
                        winsound.PlaySound(alias, winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
                    except RuntimeError as error:
                        self.log("alert_error", message=str(error))
        if self.instant:
            self.instant.image(observer, seq, rendered_ns, pixels, canvas, result,
                               self.pause_confirmed or (new_status and risk))
            return
        if canvas is None or self.saved_count >= 600:
            return
        new_clip = (not save_review and new_status and risk and rendered_ns > self.clip_end_ns
                    and self.clips < 4)
        forced = new_clip or (new_status and risk)
        if not self.offline and not forced and rendered_ns - self.last_review_ns < SECOND // 10:
            return
        ok, jpeg = cv2.imencode(".jpg", observer.annotate(canvas, result), [cv2.IMWRITE_JPEG_QUALITY, 88])
        if not ok:
            raise RuntimeError("Could not encode Guardian review frame.")
        self.last_review_ns = rendered_ns
        if new_clip:
            for saved in self.buffer:
                self.save(*saved)
            self.clip_end_ns = rendered_ns + SECOND
            self.clips += 1
        row = (seq, rendered_ns, jpeg, pixels if self.save_raw else None)
        if save_review or rendered_ns <= self.clip_end_ns:
            self.save(*row)
        if not save_review:
            self.buffer.append(row)

    def drain(self):
        if self.instant:
            for task in self.instant.pending:
                task.result()
        for task in self.pending_raw:
            task.result()
