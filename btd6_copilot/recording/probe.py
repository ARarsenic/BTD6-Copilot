"""Capture and manually armed, visually verified input experiments."""

from dataclasses import asdict
from datetime import datetime, timezone
from importlib.metadata import version
import json
from pathlib import Path
import platform
from time import perf_counter_ns, sleep

from ..win32.capture import Capture
from ..common import MS, SECOND, load_image


class Run:
    def __init__(self, args, identity):
        self.directory = args.out
        self.directory.mkdir(parents=True, exist_ok=False)
        self.samples = 0
        self.max_samples = args.max_samples
        self.events = (self.directory / "events.jsonl").open("x", encoding="utf-8", buffering=1)
        self.log(
            "run", schema=1, command=args.command, utc=datetime.now(timezone.utc).isoformat(),
            os=platform.platform(), python=platform.python_version(), backend="WGC",
            backend_version=version("windows-capture"), target=asdict(identity),
            setup={key: getattr(args, key) for key in (
                "game_version", "map", "mode", "language", "display", "condition", "speed", "note",
            )},
        )

    def log(self, event, **data):
        self.events.write(json.dumps({"event": event, "logged_ns": perf_counter_ns(), **data},
                                     ensure_ascii=False) + "\n")

    def save(self, frame, label=None):
        import cv2

        if label is None and self.samples >= self.max_samples:
            return
        client = frame.client_pixels()
        if client is None and (frame.geometry.minimized or not frame.geometry.visible):
            return
        label = label or "sample"
        name = f"{frame.seq:06d}-{label}-{'client' if client is not None else 'raw'}.png"
        pixels = client if client is not None else frame.pixels[:, :, :3]
        success, png = cv2.imencode(".png", pixels, [cv2.IMWRITE_PNG_COMPRESSION, 1])
        if not success:
            raise RuntimeError("PNG encoding failed.")
        png.tofile(str(self.directory / name))
        self.log("sample", seq=frame.seq, path=name, area="client" if client is not None else "raw",
                 rendered_ns=frame.rendered_ns)
        if label == "sample":
            self.samples += 1

    def close(self):
        self.events.close()


class FrameLog:
    def __init__(self):
        self.last_seq = 0
        self.last_rendered = 0
        self.last_version = 0
        self.last_preview = None

    def record(self, run, frame):
        import cv2

        now = perf_counter_ns()
        timestamp_valid = 0 < frame.rendered_ns <= frame.arrived_ns <= now
        age = (now - frame.rendered_ns) / MS if timestamp_valid else None
        client = frame.client_pixels()
        height, width = frame.pixels.shape[:2]
        preview = cv2.resize((client if client is not None else frame.pixels[:, :, :3]),
                             (64, 36), interpolation=cv2.INTER_AREA)
        same_geometry = self.last_version == frame.geometry_version
        changed = bool((preview != self.last_preview).any()) if same_geometry else None
        black = int(preview.max()) <= 3
        fresh = timestamp_valid and frame.rendered_ns > self.last_rendered
        run.log(
            "frame", seq=frame.seq, rendered_ns=frame.rendered_ns, arrived_ns=frame.arrived_ns,
            age_ms=age, callback_age_ms=(frame.arrived_ns - frame.rendered_ns) / MS if timestamp_valid else None,
            interval_ms=(frame.rendered_ns - self.last_rendered) / MS if fresh and self.last_rendered else None,
            fresh=fresh, dropped=frame.seq - self.last_seq - 1 if self.last_seq else 0,
            black=black, changed=changed,
            geometry=asdict(frame.geometry), geometry_version=frame.geometry_version,
            foreground=frame.foreground, size=[width, height], crop=frame.crop,
        )
        self.last_seq = frame.seq
        self.last_rendered = max(self.last_rendered, frame.rendered_ns) if timestamp_valid else self.last_rendered
        self.last_version = frame.geometry_version
        self.last_preview = preview
        return fresh and not black, age


class VisualCheck:
    def __init__(self, args):
        self.before = load_image(args.before)
        self.after = load_image(args.after)
        self.roi = args.roi
        self.threshold = args.tolerance
        if self.before.shape != self.after.shape:
            raise ValueError("Reference screenshots must have the same client size.")
        x, y, width, height = self.roi
        if not (x >= 0 and y >= 0 and width > 0 and height > 0
                and x + width <= self.before.shape[1] and y + height <= self.before.shape[0]):
            raise ValueError("ROI must be inside the full-size client reference screenshots.")
        self.shape = self.before.shape
        self.before = self.region(self.before)
        self.after = self.region(self.after)
        if self.distance(self.before, self.after) <= 2 * self.threshold:
            raise ValueError("The two references are too similar in the selected ROI.")

    def region(self, image):
        x, y, width, height = self.roi
        return image[y:y + height, x:x + width]

    @staticmethod
    def distance(first, second):
        import cv2

        return float(cv2.absdiff(first, second).mean()) / 255

    def scores(self, frame):
        client = frame.client_pixels()
        if client is None or client.shape != self.shape:
            return None
        region = self.region(client)
        return self.distance(self.before, region), self.distance(self.after, region)

    def match(self, scores, target):
        return scores is not None and scores[target] <= self.threshold < scores[1 - target]


def watch_window(windows, identity, run, previous):
    if windows.identity(identity.hwnd) != identity:
        raise RuntimeError("Window identity changed. Select the new HWND and start a new run.")
    current = windows.geometry(identity.hwnd), windows.foreground()
    if current != previous:
        run.log("window", geometry=asdict(current[0]), foreground=current[1])
    return current


def capture_samples(windows, identity, run, cap, args):
    frames = FrameLog()
    if args.settle:
        print(f"Measuring in {args.settle:g} seconds. Set up the window condition now.", flush=True)
        sleep(args.settle)
    start = next_sample = perf_counter_ns()
    deadline = start + int(args.seconds * SECOND)
    run.log("measurement", start_ns=start, settle_s=args.settle, seconds=args.seconds)
    state = None
    last_seen = 0
    while perf_counter_ns() < deadline:
        state = watch_window(windows, identity, run, state)
        remaining = max(0.0, (deadline - perf_counter_ns()) / SECOND)
        frame = cap.next(last_seen, timeout=min(0.1, remaining))
        if frame is None:
            continue
        last_seen = frame.seq
        if frame.arrived_ns < start:
            continue
        frames.record(run, frame)
        now = perf_counter_ns()
        if now >= next_sample and run.samples < run.max_samples:
            if windows.identity(identity.hwnd) != identity:
                raise RuntimeError("Window identity changed while sampling.")
            run.save(frame)
            next_sample = now + int(SECOND / args.sample_fps)
    status = "recorded" if frames.last_seq else "no_frames"
    run.log("result", status=status, last_sequence=frames.last_seq,
            measured_s=(perf_counter_ns() - start) / SECOND)
    print(f"{status}: last callback sequence {frames.last_seq}, {run.samples} PNG samples")
    return 0 if frames.last_seq else 2


def input_trial(windows, identity, run, cap, args, visual):
    hwnd = identity.hwnd
    frames = FrameLog()
    arm_at = perf_counter_ns() + args.delay * SECOND
    deadline = arm_at + args.timeout * SECOND
    click = args.click is not None
    prior_match = None
    state = None
    submitted_ns = None
    submitted_frame = None
    matches = 0
    final_reason = "no fresh matching before-state after countdown"
    status = "not_executed"
    run.log("armed", action="left_click" if click else "escape", click=args.click,
            arm_at_ns=arm_at, roi=args.roi, tolerance=args.tolerance,
            before_reference=str(args.before), after_reference=str(args.after))
    print(f"One input trial will begin in {args.delay:g} seconds. F12 cancels.",
          flush=True)
    try:
        while perf_counter_ns() < deadline:
            if windows.pressed(0x7B):
                final_reason = "F12"
                break
            state = watch_window(windows, identity, run, state)
            if submitted_frame is None and perf_counter_ns() >= arm_at and state[1] != hwnd:
                final_reason = "game is not in the foreground after countdown"
                break
            if submitted_frame and (state[0] != submitted_frame.geometry or state[1] != hwnd):
                final_reason = "focus or geometry changed after submission"
                break
            frame = cap.next(frames.last_seq, timeout=0.03)
            if frame is None:
                continue
            skipped = frame.seq != frames.last_seq + 1
            good, age_ms = frames.record(run, frame)
            if skipped:
                matches = 0
                prior_match = None
            if (not good or age_ms > args.max_age_ms or frame.foreground != hwnd
                    or frame.geometry != state[0] or state[1] != hwnd):
                matches = 0
                prior_match = None
                continue
            scores = visual.scores(frame)
            run.log("visual", seq=frame.seq, scores=scores)
            if submitted_frame:
                if frame.geometry_version != submitted_frame.geometry_version:
                    final_reason = "capture geometry version changed after submission"
                    break
                if frame.rendered_ns > submitted_ns and visual.match(scores, 1):
                    matches += 1
                    if matches == 2:
                        confirmed_ns = perf_counter_ns()
                        if confirmed_ns >= deadline:
                            break
                        run.log("confirmation", seq=frame.seq,
                                input_to_confirm_ms=(confirmed_ns - submitted_ns) / MS,
                                before_render_to_confirm_ms=(confirmed_ns - submitted_frame.rendered_ns) / MS)
                        status, final_reason = "confirmed", "two new frames match the after-state"
                        run.save(frame, "confirmed")
                        break
                else:
                    matches = 0
                continue
            if not visual.match(scores, 0):
                prior_match = None
                continue
            consecutive = prior_match == frame.geometry_version
            prior_match = frame.geometry_version
            if perf_counter_ns() < arm_at or not consecutive:
                continue
            # Save the matching state before submission; reacquire a fresh frame after encoding.
            if not run.samples:
                run.save(frame)
                continue
            if any(windows.pressed(key) for key in (0x10, 0x11, 0x12, 0x5B, 0x5C, 0x01, 0x1B)):
                final_reason = "a modifier or tested input is pressed"
                break
            if click:
                x, y = args.click
                left, top, right, bottom = frame.geometry.client
                if not (0 <= x < right - left and 0 <= y < bottom - top
                        and windows.click_hits(hwnd, left + x, top + y)):
                    final_reason = "mouse is not over the specified client point in the game"
                    break
            if (windows.identity(hwnd) != identity or windows.geometry(hwnd) != frame.geometry
                    or windows.pressed(0x7B) or windows.foreground() != hwnd):
                final_reason = "input-time window, focus, geometry or stop check failed"
                break
            submitted_ns = perf_counter_ns()
            if submitted_ns >= deadline or submitted_ns - frame.rendered_ns > args.max_age_ms * MS:
                continue
            status, final_reason = "unknown", "timed out waiting for visual confirmation"
            result = windows.send_pair(click)
            run.log("input", seq=frame.seq, submitted_ns=submitted_ns, foreground=hwnd,
                    target=hwnd, geometry_version=frame.geometry_version, **result)
            if result["sent"] != 2:
                status = "unknown" if result["sent"] else "not_executed"
                final_reason = "SendInput did not accept the full batch"
                break
            submitted_frame = frame
            matches = 0
            deadline = submitted_ns + args.timeout * SECOND
            run.save(frame, "submitted-state")
    except (OSError, RuntimeError, KeyboardInterrupt) as error:
        final_reason = str(error) or type(error).__name__
    finally:
        run.log("result", status=status, reason=final_reason)
    print(f"{status}: {final_reason}")
    return 0 if status == "confirmed" else 2


def live(windows, identity, args):
    visual = VisualCheck(args) if args.command == "input-test" else None
    run = Run(args, identity)
    print(f"Logs: {run.directory.resolve()}", flush=True)
    try:
        with Capture(windows, identity) as capture:
            if visual is not None:
                return input_trial(windows, identity, run, capture, args, visual)
            return capture_samples(windows, identity, run, capture, args)
    except (Exception, KeyboardInterrupt) as error:
        run.log("error", message=str(error) or type(error).__name__)
        raise
    finally:
        run.close()
