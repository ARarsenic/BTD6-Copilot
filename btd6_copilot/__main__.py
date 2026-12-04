"""Command line for the V0.0 probes and V0.1 Guardian."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from .recording.offline import layout, replay, report
from .paths import DEFAULT_CONFIG, MAPS
from .recording.probe import live
from .win32.window import Windows


def bounded(low, high):
    def convert(text):
        value = float(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"Expected a value between {low} and {high}.")
        return value
    return convert


def handle(text):
    return int(text, 0)


def map_config(text):
    slug = text.strip().lower().replace(" ", "_")
    for folder in MAPS.iterdir():
        if folder.name == slug and folder.is_dir():
            for filename in ("16x9.json", "16x10.json"):
                if (folder / filename).is_file():
                    return folder / filename
    raise argparse.ArgumentTypeError(f"No calibrated map named {text!r} in {MAPS}.")


def target_options(parser):
    parser.add_argument("--exe", default="BloonsTD6.exe", help="Exact executable basename.")
    parser.add_argument("--hwnd", type=handle, help="Select one of the listed HWNDs (hex or decimal).")


def run_options(parser):
    target_options(parser)
    parser.add_argument("--out", type=Path, required=True, help="New directory for logs and images.")
    parser.add_argument("--game-version", default="unrecorded")
    parser.add_argument("--map", default="monkey_meadow")
    parser.add_argument("--mode", default="standard")
    parser.add_argument("--language", default="en")
    parser.add_argument("--display", default="unrecorded", help="Window mode, UI scale, and monitor setup.")
    parser.add_argument("--condition", default="unrecorded",
                        choices=["unrecorded", "foreground", "unfocused", "partial_occlusion",
                                 "full_occlusion", "minimized", "move", "cross_monitor", "rebuild"])
    parser.add_argument("--speed", default="unrecorded", choices=["unrecorded", "normal", "fast"])
    parser.add_argument("--note", default="", help="Trial notes and manually verified conditions.")


def parser():
    root = argparse.ArgumentParser(prog="python -m btd6_copilot", description="BTD6 Copilot probes and Guardian")
    root.add_argument("--version", action="version", version="%(prog)s 0.1")
    commands = root.add_subparsers(dest="command", required=True)
    windows = commands.add_parser("windows", help="List matching visible top-level HWNDs.")
    target_options(windows)
    capture = commands.add_parser("capture", help="Observe and record a bounded window sample.")
    run_options(capture)
    capture.add_argument("--seconds", type=bounded(0.1, 180), default=10)
    capture.add_argument("--settle", type=bounded(0, 30), default=0,
                         help="Seconds to arrange focus or occlusion before measuring.")
    capture.add_argument("--sample-fps", type=bounded(0.1, 30), default=4)
    capture.add_argument("--max-samples", type=int, choices=range(0, 601), metavar="0..600", default=40)
    trial = commands.add_parser("input-test", help="Arm one reversible foreground input trial.")
    run_options(trial)
    action = trial.add_mutually_exclusive_group(required=True)
    action.add_argument("--escape", action="store_true", help="Send one Escape down/up batch.")
    action.add_argument("--click", type=int, nargs=2, metavar=("X", "Y"),
                        help="Click only if the cursor is already on this client position.")
    trial.add_argument("--enable-input", action="store_true", required=True)
    trial.add_argument("--before", type=Path, required=True)
    trial.add_argument("--after", type=Path, required=True)
    trial.add_argument("--roi", type=int, nargs=4, metavar=("X", "Y", "WIDTH", "HEIGHT"), required=True)
    trial.add_argument("--delay", type=bounded(2, 30), default=5)
    trial.add_argument("--timeout", type=bounded(0.1, 10), default=3)
    trial.add_argument("--max-age-ms", type=bounded(5, 250), default=120)
    trial.add_argument("--tolerance", type=bounded(0.001, 0.10), default=0.025)
    trial.set_defaults(max_samples=1)
    play = commands.add_parser("replay", help="Step through or play back recorded PNG samples.")
    play.add_argument("run", type=Path)
    play.add_argument("--export", nargs="?", const=True, type=Path, metavar="FILE.mp4",
                      help="Write an MP4. Defaults to <run>.mp4 beside the recording.")
    play.add_argument("--raw", action="store_true", help="Use original frames without Guardian annotations.")
    summary = commands.add_parser("report", help="Build the compatibility and latency report.")
    summary.add_argument("runs", type=Path, nargs="+")
    summary.add_argument("--sl-annotations", type=Path)
    summary.add_argument("--out", type=Path, help="New Markdown file. Defaults to stdout.")
    calibrate = commands.add_parser("layout", help="Fit scale and translation and validate independent points.")
    calibrate.add_argument("points", type=Path)
    calibrate.add_argument("--threshold", type=bounded(0.0001, 0.1), default=0.005)
    commands.add_parser("guardian-ui", help="Open the Guardian desktop control panel.")
    guardian = commands.add_parser("guardian", help="Monitor a map exit and optionally protect a live game.")
    guardian.add_argument("--enable-input", action="store_true", help="Slow down on warning and open settings on urgent in a foreground game.")
    guardian.add_argument("--always-on", action="store_true",
                          help="Continue observing after protection, enable foreground F9 quick SL and idle panel closing.")
    guardian.add_argument("--panel-idle-seconds", type=bounded(1, 3600), default=5,
                          help="In always-on mode, close a detected upgrade panel after this much input inactivity.")
    guardian.add_argument("--auto-sl", action="store_true",
                          help="After a confirmed automatic pause, restore the calibrated map save.")
    guardian.add_argument("--instant-replay", action="store_true",
                          help="Keep the last 20 seconds in memory. Save on confirmed pause or F8.")
    guardian.add_argument("--focus-on-warning", action="store_true",
                          help="With --enable-input, request game focus on a live warning or urgent risk.")
    target_options(guardian)
    guardian.add_argument("--out", type=Path, required=True)
    guardian.add_argument("--recording", type=Path, help="Analyze a saved capture instead of watching live.")
    selection = guardian.add_mutually_exclusive_group()
    selection.add_argument("--map", type=map_config, dest="config", metavar="NAME",
                           help="Calibrated map folder name, e.g. tree_stump. Selects aspect automatically.")
    selection.add_argument("--config", type=Path)
    guardian.set_defaults(config=DEFAULT_CONFIG)
    guardian.add_argument("--reference", type=Path, help="Override the clean client PNG from the map config.")
    guardian.add_argument("--seconds", type=bounded(0.1, 86400),
                          help="Live time limit. Default: unlimited with --instant-replay, otherwise 30 seconds.")
    guardian.add_argument("--max-age-ms", type=bounded(5, 250), default=120)
    guardian.add_argument("--speed", choices=["normal", "fast", "unrecorded"], default="unrecorded")
    guardian.add_argument("--quiet", action="store_true", help="Disable live warning sounds.")
    guardian.add_argument("--save-review", action="store_true",
                          help="Save sampled overlays throughout live observation (up to 600).")
    guardian.add_argument("--save-raw", action="store_true",
                          help="Save a full-resolution client PNG alongside each overlay for later analysis.")
    editor = commands.add_parser("map-editor", help="Visually calibrate a map from client screenshots.")
    editor.add_argument("--map", required=True, help="Map folder name, for example tree_stump.")
    editor.add_argument("--reference", type=Path, help="Clean gameplay screenshot (opens a chooser if omitted).")
    editor.add_argument("--guide", type=Path, help="Between-round screenshot with visible path arrows.")
    editor.add_argument("--route-from", type=Path, help="Project an existing exit route onto the new screenshot for adjustment.")
    return root


def main():
    args = parser().parse_args()
    try:
        if args.command == "guardian-ui":
            from .guardian.desktop import launch
            return launch()
        if args.command == "map-editor":
            from .calibration.map_editor import edit_map
            return edit_map(args)
        if args.command == "replay":
            output = args.export
            if output is True:
                output = args.run.resolve().with_name(args.run.resolve().name + ".mp4")
            replay(args.run, output, args.raw)
            return 0
        if args.command == "layout":
            result = layout(args.points, args.threshold)
            print(json.dumps(result, indent=2, allow_nan=False))
            return 0 if result["passed"] else 2
        if args.command == "report":
            output = report(args.runs, args.sl_annotations)
            if args.out:
                with args.out.open("x", encoding="utf-8") as file:
                    file.write(output)
            else:
                print(output, end="")
            return 0
        if args.command == "guardian" and args.recording:
            from .guardian.session import run_guardian

            return run_guardian(args)
        windows = Windows()
        matches = [pair for pair in windows.windows(args.exe) if args.hwnd is None or args.hwnd == pair[0].hwnd]
        if args.command == "windows":
            items = [{"title": title, **asdict(identity), "hwnd_hex": hex(identity.hwnd),
                      "geometry": asdict(windows.geometry(identity.hwnd)),
                      "foreground": windows.foreground() == identity.hwnd}
                     for identity, title in matches]
            print(json.dumps(items, indent=2, ensure_ascii=True))
            return 0
        if len(matches) != 1:
            raise RuntimeError(f"Found {len(matches)} matching windows. Use windows to find the game HWND.")
        if args.command == "guardian":
            from .guardian.session import run_guardian

            return run_guardian(args, windows, matches[0][0])
        return live(windows, matches[0][0], args)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
