"""Run Guardian on a live game window or recorded frames."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from time import perf_counter_ns

from ..common import MS, SECOND, load_image
from ..paths import MAPS, resolve_config
from ..recording.observation_log import ObservationLog
from ..recording.offline import load_json, records
from ..vision.panels import UpgradePanel
from ..win32.capture import Capture
from .observer import MAX_GAP_S, Observer
from .protection import Protection, restore_save
from .save_load import SaveLoad, map_position


class LayoutObservers:
    def __init__(self, default, profiles):
        self.default = self.active = default
        self.profiles = profiles

    def select(self, pixels):
        height, width = pixels.shape[:2]
        chosen = next((profile for profile in self.profiles
                       if abs(width / height / (profile.width / profile.height) - 1) <= .005),
                      self.default)
        if chosen is not self.active:
            chosen.last_ns = None
            self.active = chosen
        return chosen


def observe_recording(args, layouts, log, samples):
    for row in samples:
        sample = load_image(args.recording / (row.get("client_path") or row["path"]))
        observer = layouts.select(sample)
        timestamp = row["rendered_ns"]
        if timestamp <= 0:
            result, canvas = observer.unknown("invalid recorded timestamp", sample)
        else:
            result, canvas = observer.observe(sample, timestamp, sample.shape)
        log.frame(observer, row["seq"], timestamp, result, canvas, save_review=True, pixels=sample)


def observe_live(args, layouts, log, windows, identity, sl=None, stopped=lambda: False):
    protection = Protection(args.focus_on_warning) if args.enable_input else None
    panel = UpgradePanel() if args.always_on else None
    observer = layouts.active
    seconds = args.seconds if args.seconds is not None or args.instant_replay or args.always_on else 30
    end_ns = None if seconds is None else perf_counter_ns() + int(seconds * SECOND)
    last_rx = perf_counter_ns()
    previous_capture_state = None
    held = False
    seq = 0
    quick_until = 0
    last_round = None
    last_round_ns = 0
    paused_round = None
    with (windows.quick_sl_hotkey() if args.always_on and sl else nullcontext()), Capture(windows, identity) as capture:
        while not stopped() and (end_ns is None or perf_counter_ns() < end_ns) and not windows.pressed(0x7B):
            if windows.identity(identity.hwnd) != identity:
                raise RuntimeError("Window identity changed. Select the new HWND.")
            frame = capture.next(seq)
            now = perf_counter_ns()
            if quick_until and now >= quick_until:
                print("F9: no verified game round or pause menu; still observing.", flush=True)
                quick_until = 0
            if args.always_on and sl and windows.take_quick_sl() and windows.foreground() == identity.hwnd:
                quick_until = now + SECOND
            if log.instant:
                pressed = windows.pressed(0x77)  # F8
                manual = pressed and not held
                held = pressed
                log.instant.trim(now)
                if manual and frame is None:
                    log.instant.save(now, "manual")
            if frame is None and now - last_rx <= MAX_GAP_S * SECOND:
                continue
            minimized = frame.geometry.minimized if frame else bool(windows.IsIconic(identity.hwnd))
            foreground = (frame.foreground if frame else windows.foreground()) == identity.hwnd
            delivery = "receiving" if frame else "stalled"
            state = (foreground, minimized, delivery)
            if state != previous_capture_state:
                log.log("capture_state", observed_ns=now, seq=frame.seq if frame else seq,
                        foreground=foreground, minimized=minimized, delivery=delivery)
                previous_capture_state = state
            if frame is None:
                if now - last_rx > MAX_GAP_S * SECOND and log.previous_status != "unknown":
                    result, _ = observer.unknown("capture stopped delivering frames")
                    log.frame(observer, seq, now, result, None, save_review=False)
                continue
            last_rx, seq = now, frame.seq
            pixels = frame.client_pixels()
            age = (now - frame.rendered_ns) / MS
            if pixels is None:
                result, canvas = observer.unknown("game window is minimized" if minimized else "missing client crop")
            elif not 0 <= age <= args.max_age_ms:
                result, canvas = observer.unknown("stale live frame")
            else:
                observer = layouts.select(pixels)
                result, canvas = observer.observe(pixels, frame.rendered_ns, frame.geometry_version)
            if not foreground or windows.foreground() != identity.hwnd:
                quick_until = 0
            quick = now < quick_until
            in_settings = result["reason"] == "settings menu open"
            if result.get("round") and "alignment_px" in result:
                last_round, last_round_ns = result["round"], now
                paused_round = None
            elif in_settings and now-last_round_ns < SECOND:
                paused_round = last_round
            elif not in_settings and now-last_round_ns >= SECOND:
                paused_round = None
            if quick and in_settings and paused_round and not protection.pending:
                protection.pause_round = paused_round
                protection.manual_pause = True
                log.log("action_result", seq=seq, action="pause", status="confirmed", source="F9")
                finished = True
            else:
                finished = protection and protection.step(
                    windows, identity, frame, pixels, observer, result, args.max_age_ms, log,
                    quick=quick, panel=panel,
                    idle_ms=args.panel_idle_seconds*1000, stopped=stopped)
            if protection and protection.pending == "pause" and quick:
                protection.manual_pause = True
                quick_until = 0
            log.frame(observer, seq, frame.rendered_ns, result, canvas, args.save_review,
                      age_ms=age, pixels=pixels)
            if log.instant and (manual or log.pause_confirmed):
                log.instant.save(perf_counter_ns(), "confirmed_pause" if log.pause_confirmed else "manual")
            if finished:
                outcome = None
                if sl and log.pause_confirmed and (args.auto_sl or protection.manual_pause):
                    if protection.pause_round is None:
                        log.log("sl_result", seq=seq, reason="round not verified before pause")
                        print("Auto SL stopped: round not verified before pause.", flush=True)
                    else:
                        seq, outcome = restore_save(sl, capture, seq, protection.pause_round, frame.geometry,
                                                    observer, windows, identity, args, log, end_ns, stopped=stopped)
                    if not args.always_on or outcome == "F12 pressed":
                        break
                if args.always_on:
                    protection = Protection(args.focus_on_warning)
                    protection.wait_for_clear = not log.pause_confirmed or outcome not in (None, "restored")
                    if sl:
                        sl.stage, sl.previous = "home", None
                        windows.take_quick_sl()
                    quick_until = 0
                    log.pause_confirmed = False
                    if outcome is not None:
                        last_round = paused_round = None
                        last_round_ns = 0
                        observer.last_ns = None
                    continue
                if log.instant and not log.pause_confirmed:
                    protection = None
                    print("Pause unconfirmed; observing only. Press F8 to save the replay.", flush=True)
                    continue
                break


def run_guardian(args, windows=None, identity=None, *, stopped=lambda: False, on_event=None):
    if args.focus_on_warning and (not args.enable_input or args.recording):
        raise ValueError("--focus-on-warning requires live observation with --enable-input.")
    if args.instant_replay and (args.recording or args.save_review or args.save_raw):
        raise ValueError("--instant-replay is a live recording mode. Omit --recording, --save-review and --save-raw.")
    args.config = resolve_config(args.config)
    config = load_json(args.config)
    if "base_profile" in config:
        base = args.config.with_name(config["base_profile"])
        config = {**load_json(base), **config}
    sl = None
    if args.auto_sl or args.always_on:
        if not args.enable_input or args.recording:
            raise ValueError("--auto-sl and --always-on require live --enable-input.")
        metadata = args.config.parent / "sl.json"
        entry = load_json(metadata) if metadata.is_file() else {}
        name = entry.get("name") or config.get("sl_map") or metadata.parent.resolve().name
        if args.auto_sl or map_position(name) is not None:
            card = metadata.parent / entry["card"] if entry.get("card") else None
            sl = SaveLoad(name, card)
        else:
            print("Always-on monitoring active; F9 unavailable for this map.", flush=True)
    reference = args.reference or args.config.parent / config["reference"]
    guide_reference = args.config.parent / config["guide_reference"]
    observer = Observer(config, reference, guide_reference)
    profiles = [observer]
    siblings = list(config.get("aspect_profiles", []))
    if args.config.resolve().parent.parent == MAPS and args.config.name in ("16x9.json", "16x10.json"):
        siblings = [name for name in ("16x9.json", "16x10.json")
                    if name != args.config.name and (args.config.parent / name).is_file()]
    for filename in siblings:
        path = args.config.parent / filename
        profile = load_json(path)
        profiles.append(Observer(profile, path.parent / profile["reference"],
                                 path.parent / profile["guide_reference"]))
    layouts = LayoutObservers(observer, profiles)
    samples = None
    if args.recording:
        samples = [row for row in records(args.recording)
                   if row["event"] == "sample" and (row["area"] == "client" or row.get("client_path"))]
        if not samples:
            raise ValueError("Recording has no client screenshots. Use capture or Guardian --save-raw.")
    args.out.mkdir(parents=True, exist_ok=args.instant_replay)
    print(f"Guardian observation: {args.out.resolve()}", flush=True)
    output = nullcontext() if args.instant_replay else (args.out / "events.jsonl").open("x", encoding="utf-8", buffering=1)
    with output as stream, ThreadPoolExecutor(1) as writer:
        log = ObservationLog(args, stream, writer, on_event)
        try:
            if samples is not None:
                observe_recording(args, layouts, log, samples)
            else:
                observe_live(args, layouts, log, windows, identity, sl, stopped)
            log.drain()
        except (Exception, KeyboardInterrupt) as error:
            log.log("error", message=str(error) or type(error).__name__)
            raise
        log.log("result", status="recorded", review_images=log.saved_count, raw_images=log.raw_count,
                raw_skipped=log.raw_skipped, risk_clips=log.clips)
    return 0
