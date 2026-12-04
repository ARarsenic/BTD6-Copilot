"""Verified live input and save restoration."""

from time import perf_counter_ns

import cv2

from ..common import MS, SECOND, load_image
from ..paths import HUD_TEMPLATES


class Protection:
    def __init__(self, focus_on_warning=False):
        self.focus_on_warning = focus_on_warning
        self.last_focus_request = -SECOND
        folder = HUD_TEMPLATES
        self.templates = {name: [cv2.resize(load_image(folder / (name + ".png")), None, fx=s, fy=s)
                                 for s in (.9, 1., 1.1)]
                          for name in ("pause_title",)}
        self.pending = None
        self.pause_round = None
        self.manual_pause = False
        self.panel_point = None
        self.wait_for_clear = False
        self.submitted = 0
        self.slow_locked = False

    def locate(self, image, name):
        h, w = image.shape[:2]
        if name == "pause_title":
            x, y, end_x, end_y = w*2//5, h//8, w*3//5, h//3
        else:
            x, y, end_x, end_y = w*9//10, h*4//5, w, h
        search = image[y:end_y, x:end_x]
        for template in self.templates[name]:
            scores = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
            _, score, _, (u, v) = cv2.minMaxLoc(scores)
            th, tw = template.shape[:2]
            if score >= .91 and cv2.absdiff(search[v:v+th, u:u+tw], template).mean() < 22:
                return x+u+tw//2, y+v+th//2
        return None

    def step(self, windows, identity, frame, pixels, observer, result, max_age, log,
             quick=False, panel=None, idle_ms=5000, stopped=lambda: False):
        if stopped():
            return False
        now = perf_counter_ns()
        hwnd = identity.hwnd
        if result["status"] in ("warning", "urgent"):
            result["foreground_at_capture"] = frame.foreground == hwnd
            result["foreground_at_decision"] = windows.foreground() == hwnd
            if (self.focus_on_warning and not result["foreground_at_decision"]
                    and self.pending != "pause" and pixels is not None
                    and ("alignment_px" in result or "settings_point" in result)
                    and not frame.geometry.minimized and now-self.last_focus_request >= SECOND
                    and 0 <= now-frame.rendered_ns <= max_age*MS and not windows.pressed(0x7B)
                    and windows.identity(hwnd) == identity and windows.geometry(hwnd) == frame.geometry):
                self.last_focus_request = now
                accepted = bool(windows.SetForegroundWindow(hwnd))
                log.log("focus_request", seq=frame.seq, status=result["status"], accepted=accepted,
                        foreground_after=windows.foreground() == hwnd)
                return False
        def ready():
            return (not stopped() and frame.foreground == hwnd and windows.foreground() == hwnd
                    and windows.identity(hwnd) == identity and windows.geometry(hwnd) == frame.geometry
                    and not windows.pressed(0x7B) and 0 <= perf_counter_ns()-frame.rendered_ns <= max_age*MS)
        if pixels is None or not ready():
            self.panel_point = None
            return False
        try:
            image = observer.resize(pixels)
        except ValueError:
            return False
        if self.pending and frame.rendered_ns > self.submitted:
            pause = self.pending == "pause"
            confirmed = ((result["reason"] == "settings menu open" or self.locate(image, "pause_title"))
                         if pause else result.get("round_control") == "speed_normal")
            if confirmed or now-self.submitted > 2*SECOND:
                log.log("action_result", action=self.pending, seq=frame.seq,
                        status="confirmed" if confirmed else "unconfirmed")
                self.pending = None
                if pause:
                    return True
                if confirmed:
                    self.slow_locked = False
        if self.pending == "pause":
            return False
        aligned = "alignment_px" in result or "settings_point" in result
        if self.wait_for_clear:
            if quick or (aligned and result["status"] in ("observing", "waiting")):
                self.wait_for_clear = False
            else:
                return False
        if self.slow_locked and not self.pending:
            if result.get("round_control") == "speed_normal":
                self.slow_locked = False
        if aligned and ((quick and result.get("round")) or result["status"] == "urgent"):
            gear = observer.config.get("settings_anchor")
            if gear is None:
                return False
            x, y, w, h = observer.config["anchors"][gear]
            dx, dy = result.get("alignment_px", (0,0))
            target = result.get("settings_point", (x+w//2+dx, y+h//2+dy))
            action = "pause"
            self.pause_round = result.get("round") if "alignment_px" in result else None
        elif aligned and result["status"] == "warning" and not self.slow_locked:
            state, target = result.get("round_control"), result.get("round_control_point")
            result["speed_state"] = state
            if state != "speed_fast" or target is None:
                return False
            action = "slow"
        elif panel and not self.pending and (quick or windows.idle_ms() >= idle_ms):
            target = panel.locate(image)
            previous, self.panel_point = self.panel_point, target
            if not target or target != previous:
                return False
            action = "close_upgrade_panel"
        else:
            self.panel_point = None
            return False
        left, top, right, bottom = frame.geometry.client
        sx = left + round(target[0]*(right-left)/observer.width)
        sy = top + round(target[1]*(bottom-top)/observer.height)
        if (not ready() or any(windows.pressed(k) for k in (1, 2, 16, 17, 18, 91, 92))
                or (action == "close_upgrade_panel" and not quick and (windows.idle_ms() < idle_ms
                    or any(windows.pressed(k) for k in range(1, 255))))
                or not windows.SetCursorPos(sx, sy) or not windows.click_hits(hwnd, sx, sy) or not ready()):
            return False
        self.submitted = perf_counter_ns()
        receipt = windows.send_pair(True)
        if action == "close_upgrade_panel":
            self.panel_point = None
        else:
            self.pending = action
            self.slow_locked = True
            if action == "pause":
                self.manual_pause = quick
        route = {}
        if action in ("slow", "pause") and not quick and result.get("route"):
            route = {"route": result["route"], "remaining_px": result.get("remaining_px")}
        log.log("action", action=action, seq=frame.seq, **route, **receipt)
        return False


def restore_save(sl, capture, seq, expected_round, geometry, observer, windows, identity, args, log, end_ns, stopped=lambda: False):
    hwnd = identity.hwnd
    deadline = perf_counter_ns() + 12*SECOND
    last_stamp = 0
    reason = "menu timeout"
    while perf_counter_ns() < deadline:
        if end_ns is not None and perf_counter_ns() >= end_ns:
            reason = "session time limit"
            break
        def interruption():
            if stopped():
                return "stopped"
            if windows.pressed(0x7B):
                return "F12 pressed"
            if windows.foreground() != hwnd:
                return "focus lost"
            if windows.identity(hwnd) != identity:
                return "window identity changed"
            if windows.geometry(hwnd) != geometry:
                return "window geometry changed"
            return None
        interrupted = interruption()
        if interrupted:
            reason = interrupted
            break
        frame = capture.next(seq)
        if frame is None:
            continue
        seq = frame.seq
        def fresh():
            return (frame.foreground == hwnd and frame.geometry == geometry
                    and 0 <= perf_counter_ns()-frame.rendered_ns <= args.max_age_ms*MS)
        pixels = frame.client_pixels()
        if pixels is None or frame.rendered_ns <= last_stamp or not fresh():
            sl.previous = None
            continue
        last_stamp = frame.rendered_ns
        image = observer.resize(pixels)
        observation = {}
        if sl.stage == "restore":
            observation, _ = observer.observe(pixels, last_stamp, frame.geometry_version)
        decision = sl.next_action(image, observation, expected_round)
        if log.instant:
            log.instant.image(observer, seq, last_stamp, pixels, None, observation, False)
        if not decision:
            continue
        action, target = decision
        if action in ("restored", "wrong_round"):
            reason = action
            break
        left, top, right, bottom = geometry.client
        sx = left + round(target[0]*(right-left)/observer.width)
        sy = top + round(target[1]*(bottom-top)/observer.height)
        if not fresh():
            continue
        if (interruption() or any(windows.pressed(k) for k in (1, 2, 16, 17, 18, 91, 92))
                or not windows.SetCursorPos(sx, sy) or not windows.click_hits(hwnd, sx, sy)
                or interruption() or not fresh()):
            reason = interruption() or "click cancelled"
            break
        receipt = windows.send_pair(True)
        log.log("sl_action", seq=seq, action=action, **receipt)
        if receipt["sent"] != 2:
            reason = "incomplete click"
            break
        sl.advance(action)
        deadline = perf_counter_ns() + 12*SECOND
    log.log("sl_result", seq=seq, stage=sl.stage, reason=reason, expected_round=expected_round)
    print(f"Auto SL: {reason} ({sl.stage}, round {expected_round})", flush=True)
    if log.instant:
        log.instant.save(perf_counter_ns(), "sl_" + reason.replace(" ", "_"))
    return seq, reason
