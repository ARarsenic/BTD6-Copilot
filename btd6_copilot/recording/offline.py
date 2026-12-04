"""Review samples and summarize V0.0 experiments offline."""

from collections import Counter
import json
from math import ceil, hypot
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from ..common import MS, SECOND, load_image


def records(directory):
    with (directory / "events.jsonl").open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    if not rows or rows[0].get("event") != "run" or rows[0].get("schema") != 1:
        raise ValueError(f"Unsupported or missing run metadata in {directory}.")
    return rows


def export_video(directory, samples, output):
    import cv2

    if output.suffix.lower() != ".mp4":
        raise ValueError("Use an .mp4 filename for video export.")
    if output.exists():
        raise FileExistsError(f"Video already exists: {output}")
    fps = 30
    start = samples[0]["rendered_ns"]
    # Keep the current sample on screen up to the next capture timestamp.
    ticks = [((sample["rendered_ns"] - start) * fps + SECOND - 1) // SECOND for sample in samples]
    if any(b["rendered_ns"] < a["rendered_ns"] for a, b in zip(samples, samples[1:])):
        raise ValueError("Replay timestamps are out of order.")
    ticks.append(ticks[-1] + 1)
    first = load_image(directory / samples[0]["path"])
    h, w = first.shape[:2]
    width, height = w + w % 2, h + h % 2
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as staging:
        temp = Path(staging) / "video.mp4"
        writer = cv2.VideoWriter(str(temp), cv2.CAP_MSMF, cv2.VideoWriter_fourcc(*"H264"),
                                 fps, (width, height))
        try:
            if not writer.isOpened():
                raise RuntimeError("Windows Media Foundation could not open the H.264 video encoder.")
            for index, sample in enumerate(samples):
                if ticks[index + 1] == ticks[index]:
                    continue
                frame = first if index == 0 else load_image(directory / sample["path"])
                fh, fw = frame.shape[:2]
                scale = min(width / fw, height / fh)
                size = (max(1, round(fw * scale)), max(1, round(fh * scale)))
                if size != (fw, fh):
                    frame = cv2.resize(frame, size, interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
                pad_x, pad_y = width - size[0], height - size[1]
                if pad_x or pad_y:
                    frame = cv2.copyMakeBorder(frame, pad_y//2, pad_y-pad_y//2, pad_x//2, pad_x-pad_x//2,
                                               cv2.BORDER_CONSTANT)
                for _ in range(ticks[index], ticks[index + 1]):
                    writer.write(frame)
        finally:
            writer.release()
        temp.rename(output)
    print(f"Exported {ticks[-1] / fps:.2f}s, {width}x{height}: {output.resolve()}")


def replay(directory, output=None, raw=False):
    import cv2

    samples = [row for row in records(directory) if row["event"] == "sample"]
    if not samples:
        raise ValueError(f"No recorded images in {directory}")
    if raw:
        for sample in samples:
            if sample.get("area") == "review":
                if not sample.get("client_path"):
                    raise ValueError(f"No original image saved for sequence {sample['seq']}. Omit --raw.")
                sample["path"] = sample["client_path"]
    if output is not None:
        return export_video(directory, samples, output)

    import tkinter as tk
    image = load_image(directory / samples[0]["path"])
    window = tk.Tk()
    window.geometry("1000x650")
    canvas = tk.Canvas(window, bg="black", borderwidth=0, highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    item = canvas.create_image(0, 0, anchor="nw")
    index = 0
    timer = None
    photo = None
    bounds = (0, 0, 0, 0)
    failure = None

    def draw(_event=None):
        nonlocal photo, bounds
        width, height = canvas.winfo_width(), canvas.winfo_height()
        src_height, src_width = image.shape[:2]
        scale = min(width / src_width, height / src_height)
        shown_width = max(1, round(src_width * scale))
        shown_height = max(1, round(src_height * scale))
        x, y = (width - shown_width) // 2, (height - shown_height) // 2
        interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
        resized = cv2.resize(image, (shown_width, shown_height), interpolation=interpolation)
        ok, ppm = cv2.imencode(".ppm", resized)
        if not ok:
            raise RuntimeError("Could not render replay image.")
        photo = tk.PhotoImage(master=window, data=ppm.tobytes(), format="PPM")
        canvas.coords(item, x, y)
        canvas.itemconfigure(item, image=photo)
        bounds = (x, y, shown_width, shown_height)

    def show(step=0):
        nonlocal index, image
        if step:
            index += step
            image = load_image(directory / samples[index]["path"])
        sample = samples[index]
        t = (sample["rendered_ns"] - samples[0]["rendered_ns"]) / SECOND
        window.title(f"BTD6 replay · {directory.name} · {index + 1}/{len(samples)} · "
                     f"seq {sample['seq']} · {t:.2f}s")
        print(f"{sample['path']}  (seq {sample['seq']}, sample {index + 1}/{len(samples)}, "
              f"{t:+.3f}s, {image.shape[1]}x{image.shape[0]})", flush=True)
        draw()

    def print_point(event):
        left, top, width, height = bounds
        x, y = event.x - left, event.y - top
        if 0 <= x < width and 0 <= y < height:
            src_height, src_width = image.shape[:2]
            print(f"Image point: {x * src_width // width}, {y * src_height // height}", flush=True)

    def pause():
        nonlocal timer
        if timer is not None:
            window.after_cancel(timer)
            timer = None

    def close():
        pause()
        window.destroy()

    def schedule():
        nonlocal timer
        if index + 1 < len(samples):
            gap = samples[index + 1]["rendered_ns"] - samples[index]["rendered_ns"]
            timer = window.after(max(1, ceil(gap / MS)), advance)

    def advance():
        nonlocal timer
        timer = None
        show(1)
        schedule()

    def on_key(event):
        key = event.keysym.lower()
        if key in ("escape", "q"):
            close()
        elif key in ("a", "d"):
            pause()
            step = -1 if key == "a" else 1
            if 0 <= index + step < len(samples):
                show(step)
        elif key == "space":
            if timer is None:
                schedule()
            else:
                pause()

    def on_error(_type, error, _traceback):
        nonlocal failure
        failure = error
        close()

    window.report_callback_exception = on_error
    window.protocol("WM_DELETE_WINDOW", close)
    canvas.bind("<Configure>", draw)
    canvas.bind("<Button-1>", print_point)
    window.bind("<KeyPress>", on_key)
    window.after_idle(show)
    window.mainloop()
    if failure is not None:
        raise failure


def distribution(values):
    data = sorted(values)
    if not data:
        return "—"
    median = (data[(len(data) - 1) // 2] + data[len(data) // 2]) / 2
    return f"{median:.2f} / {data[ceil(0.95 * len(data)) - 1]:.2f} (n={len(data)})"


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def manual_trials(path):
    for case in load_json(path):
        rows = records(path.parent / case["run"])
        ordered = [row for row in rows if row["event"] == "sample"]
        samples = {row["seq"]: row for row in ordered}
        outcome = case["outcome"]
        if outcome not in {"same_game", "no_continue", "wrong_save", "network_popup", "defeat", "other"}:
            raise ValueError(f"Unknown SL outcome: {outcome}")
        if case["phase"] not in {"in_round", "between_rounds"}:
            raise ValueError("SL phase must be in_round or between_rounds.")
        if outcome == "same_game":
            required = ("before", "menu", "exit_confirm", "exited", "continue_entry", "resumed")
            if any(stage not in case["frames"] for stage in required):
                raise ValueError(f"A same_game observation requires screenshots for {', '.join(required)}.")
            for snapshot in ("before_hud", "after_hud"):
                fields = ("round", "lives", "cash", "tower")
                if any(case[snapshot].get(field) is None or case[snapshot][field] == "" for field in fields):
                    raise ValueError(f"{snapshot} needs round, lives, cash and tower observations.")
            if not case.get("note", "").strip():
                raise ValueError("Describe the evidence that this is the same game in the note.")
        for stage, seq in case["frames"].items():
            if (seq not in samples or samples[seq]["rendered_ns"] <= 0
                    or not (path.parent / case["run"] / samples[seq]["path"]).is_file()):
                hint = " Use the seq shown in replay."
                if seq not in samples and type(seq) is int and 1 <= seq <= len(ordered):
                    sample = ordered[seq - 1]
                    hint += f" If you mean saved image #{seq}, its seq is {sample['seq']} ({sample['path']})."
                raise ValueError(
                    f"{case['run']} {stage}: no saved, timestamped image for sequence {seq}.{hint}"
                )
        stages = ("before", "menu", "exit_confirm", "exited", "continue_entry", "resumed")
        timeline = [samples[case["frames"][s]]["rendered_ns"] for s in stages if s in case["frames"]]
        if timeline != sorted(timeline):
            raise ValueError(f"SL markers are out of order in {case['run']}.")

        def elapsed(start, end):
            markers = case["frames"]
            if start not in markers or end not in markers:
                return None
            delta = samples[markers[end]]["rendered_ns"] - samples[markers[start]]["rendered_ns"]
            if delta < 0:
                raise ValueError(f"SL marker {end} precedes {start}.")
            return delta / MS

        setup = {**rows[0]["setup"], **case.get("setup", {})}
        yield (case, setup, elapsed("exit_confirm", "exited"),
               elapsed("continue_entry", "resumed"))


def report(directories, annotations):
    lines = [
        "# V0.0 实测汇总",
        "",
        "帧统计来自 WGC。窗口条件由现场标注，变画面数来自 64×36 缩略图。"
        "输入确认以两张新帧命中后状态为准。支持范围由人工核对后确认。",
        "",
        "## 捕获兼容矩阵",
        "",
        "| 样本 | 条件与显示设置 | 客户区 / DPI | 前台帧 / 总帧 | 处理新帧 FPS | 变化 / 黑帧 / 跳过 / 无新时间戳 | 有裁切帧 | 帧龄 P50 / P95 (ms) | 结果 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    trials = {}
    metadata = []
    for directory in directories:
        rows = records(directory)
        run = rows[0]
        if run["command"] == "guardian":
            raise ValueError(f"{directory} is a Guardian review. Use replay to inspect its annotated frames.")
        setup = run["setup"]
        metadata.append((directory, run))
        frames = [row for row in rows if row["event"] == "frame"]
        result = next((row for row in reversed(rows) if row["event"] in {"result", "error"}), {})
        intervals = [row["interval_ms"] for row in frames if row["interval_ms"] is not None]
        window_rows = [row for row in rows if row["event"] in {"frame", "window"}]
        sizes = sorted({f"{rect[2] - rect[0]}×{rect[3] - rect[1]} / {r['geometry']['dpi']}"
                        for r in window_rows if not r["geometry"]["minimized"]
                        for rect in [r["geometry"]["client"]]})
        foreground = sum(row["foreground"] == run["target"]["hwnd"] for row in frames)
        changed = sum(row["changed"] is True for row in frames)
        black = sum(row["black"] for row in frames)
        dropped = sum(row["dropped"] for row in frames)
        stale = sum(not row["fresh"] for row in frames)
        measured_s = result.get("measured_s")
        fps = ((len(frames) - stale) / measured_s if measured_s
               else (1000 / mean(intervals) if intervals else None))
        cropped = sum(row["crop"] is not None for row in frames)
        age = distribution(row["age_ms"] for row in frames if row["fresh"])
        row = (
            directory, f"{setup['condition']} / {setup['display']}", ", ".join(sizes) or "—",
            f"{foreground}/{len(frames)}", f"{fps:.2f}" if fps is not None else "—",
            f"{changed} / {black} / {dropped} / {stale}", cropped, age,
            result.get("status", result.get("message", "incomplete")),
        )
        lines.append("| " + " | ".join(map(cell, row)) + " |")
        if run["command"] == "input-test":
            group = tuple(setup[key] for key in ("game_version", "map", "mode", "language", "display", "condition", "speed"))
            armed = next((row for row in rows if row["event"] == "armed"), {})
            key = (*group, ", ".join(sizes), armed.get("action", "unknown"), str(armed.get("roi", "—")),
                   armed.get("before_reference", "—"), armed.get("after_reference", "—"))
            confirmations = [row for row in rows if row["event"] == "confirmation"]
            bucket = trials.setdefault(key, [])
            bucket.append((result.get("status", "incomplete"), confirmations))
    lines.extend([
        "", "## 输入实验",
        "", "| 游戏版本 / 地图 / 模式 / 语言 / 显示 / 条件 / 速度 / 尺寸 / 输入 / ROI / 前后参考 | 结果计数 | 投递至确认 P50 / P95 (ms) | 操作前取帧至确认 P50 / P95 (ms) |",
        "| --- | --- | --- | --- |",
    ])
    for key, entries in trials.items():
        counts = Counter(status for status, _ in entries)
        confirmations = [confirmation for _, group in entries for confirmation in group]
        row = (
            " / ".join(map(str, key)), ", ".join(f"{s}: {n}" for s, n in sorted(counts.items())),
            distribution(r["input_to_confirm_ms"] for r in confirmations),
            distribution(r["before_render_to_confirm_ms"] for r in confirmations),
        )
        lines.append("| " + " | ".join(map(cell, row)) + " |")
    if not trials:
        lines.append("| 待测 | — | — | — |")
    lines.extend(["", "## 手动退出与继续",
                  "", "耗时为人工标注的画面间隔。", "",
                  "| 样本 | 版本 / 地图 / 模式 / 语言 / 速度 / 阶段 | 观察结果 | HUD 与塔位前 → 后 | 退出 / 继续 (ms) | 证据与备注 |",
                  "| --- | --- | --- | --- | --- | --- |"])
    measurements = list(manual_trials(annotations)) if annotations else []
    for case, setup, exit_ms, load_ms in measurements:
        elapsed = " / ".join(f"{value:.2f}" if value is not None else "—" for value in (exit_ms, load_ms))
        row = (case["run"], " / ".join([*(str(setup[k]) for k in ("game_version", "map", "mode", "language", "speed")), case["phase"]]),
               case["outcome"], f"{case.get('before_hud', '—')} → {case.get('after_hud', '—')}",
               elapsed, str(case["frames"]) + " " + case.get("note", ""))
        lines.append("| " + " | ".join(map(cell, row)) + " |")
    if not measurements:
        lines.append("| 待测 | — | — | — | — | — |")
    else:
        lines.extend(["",
                      f"- 退出 P50 / P95 (ms) {distribution(r[2] for r in measurements if r[2] is not None)}",
                      f"- 继续 P50 / P95 (ms) {distribution(r[3] for r in measurements if r[3] is not None)}"])
    lines.extend(["", "## 原始数据与现场条件", ""])
    for directory, run in metadata:
        lines.append(f"- {directory / 'events.jsonl'} · {run['os']} · {run['backend']} "
                     f"{run['backend_version']} · {json.dumps(run['setup'], ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def layout(path, threshold):
    data = load_json(path)
    fit, check = data["fit"], data["check"]
    if len(fit) < 2 or not check:
        raise ValueError("Provide at least two fit points and an independent check point.")
    if set(map(tuple, (p["ref"] for p in fit))) & set(map(tuple, (p["ref"] for p in check))):
        raise ValueError("Check points must differ from the fit points.")
    src_x, src_y = (mean(p["ref"][axis] for p in fit) for axis in (0, 1))
    dst_x, dst_y = (mean(p["target"][axis] for p in fit) for axis in (0, 1))
    denominator = sum((p["ref"][0] - src_x)**2 + (p["ref"][1] - src_y)**2 for p in fit)
    if denominator == 0:
        raise ValueError("Fit points have no spread.")
    numerator = sum((p["ref"][0] - src_x) * (p["target"][0] - dst_x)
                    + (p["ref"][1] - src_y) * (p["target"][1] - dst_y) for p in fit)
    scale = numerator / denominator
    dx, dy = dst_x - scale * src_x, dst_y - scale * src_y
    short_edge = min(data["target_map_size_px"])
    if not (short_edge > 0 and scale > 0):
        raise ValueError("The fitted scale and target map dimensions must be positive.")
    errors = [hypot(scale * p["ref"][0] + dx - p["target"][0],
                    scale * p["ref"][1] + dy - p["target"][1]) for p in check]
    limit = short_edge * threshold
    return {"scale": scale, "offset_px": [dx, dy], "check_errors_px": errors,
            "max_check_error_px": max(errors), "threshold_px": limit, "passed": max(errors) <= limit}
