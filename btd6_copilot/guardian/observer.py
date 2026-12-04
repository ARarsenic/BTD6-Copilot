"""Align each frame and combine independent exit observations with the shared HUD."""
import cv2
import numpy as np

from ..common import SECOND, load_image
from ..paths import HUD_TEMPLATES
from ..vision.round_control import speed_state
from ..vision.lives import LivesHUD
from ..vision.visibility import Landmarks
from .route import BloonTemplates, ExitRoute, MAX_GAP_S, map_routes


def pause_controls_visible(image, template):
    h, w = image.shape[:2]
    search = image[h*2//3:h*9//10, w*2//5:w*3//5]
    th, tw = template.shape[:2]
    if search.shape[0] < th or search.shape[1] < tw:
        return False
    _, score, _, (x,y) = cv2.minMaxLoc(cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED))
    return score >= .90 and cv2.absdiff(search[y:y+th,x:x+tw],template).mean() < 20


class Observer:
    def __init__(self, config, reference, guide_reference):
        self.config = config
        self.width, self.height = config["reference_size"]
        if self.width <= 0 or self.height <= 0:
            raise ValueError("Reference dimensions must be positive.")
        self.background = self.resize(load_image(reference))
        atlas = load_image(HUD_TEMPLATES / "round_digits.png")[:, :, 0]
        self.round_digits = np.hsplit(atlas, 11)
        self.round_variants = []
        if (self.width, self.height) == (960, 540):
            atlas = load_image(HUD_TEMPLATES / "round_16x9_28_100.png")[:, :, 0]
            self.round_variants = list(zip((2, 8, 10, 1, 0, 0), np.hsplit(atlas, 6)))
            nine = load_image(HUD_TEMPLATES / "round_16x9_digit_9.png")[:, :, 0]
            self.round_variants.append((9, nine))
        self.lives = LivesHUD(self.round_digits, 1 if self.height == 600 else .90)
        pause_controls = load_image(HUD_TEMPLATES / "pause_controls.png")
        menu_scale = self.height / 540  # The reference was captured on the 960x540 canvas.
        self.pause_controls = cv2.resize(pause_controls, None, fx=menu_scale, fy=menu_scale)
        self.landmarks = Landmarks(self.background, config["anchors"], config.get("landmarks", {}))
        guide = self.resize(load_image(guide_reference))
        self.guide_arrows = []
        for model in config["guide_arrows"]:
            x, y, w, h = model["patch"]
            self.guide_arrows.append((guide[y:y + h, x:x + w], model["search"]))
        templates = BloonTemplates()
        self.routes = [ExitRoute({**config, **route}, self.background, templates)
                       for route in map_routes(config)]
        self.last_ns = self.geometry_key = self.alignment = None
        self.guide_until_ns = 0
        if self.landmarks.match(self.background).offset is None:
            raise ValueError("Reference anchors are not usable.")
        if self.landmarks.match(guide).offset is None:
            raise ValueError("The guide-arrow image and clean map reference must use the same layout.")

    def resize(self, pixels):
        h, w = pixels.shape[:2]
        if abs((w / h) / (self.width / self.height) - 1) > .005:
            raise ValueError("Client aspect does not match the configured reference.")
        return cv2.resize(pixels, (self.width, self.height), interpolation=cv2.INTER_AREA)

    def between_rounds(self, canvas):
        for patch, (x, y, w, h) in self.guide_arrows:
            search = canvas[y:y + h, x:x + w]
            _, score, _, (u, v) = cv2.minMaxLoc(cv2.matchTemplate(search, patch, cv2.TM_CCOEFF_NORMED))
            if score >= .86:
                height, width = patch.shape[:2]
                if cv2.absdiff(search[v:v + height, u:u + width], patch).mean() < 35:
                    return True
        return False

    def unknown(self, reason, canvas=None, **details):
        for route in self.routes:
            if reason != "insufficient agreeing map landmarks":
                route.bad_approach = None
            route.queue_history = None
            route.hull_evidence.clear()
            route.tracks.clear()
        return {"status": "unknown", "reason": reason, "tracks": [], "anchor_scores": None} | details, canvas

    def observe(self, pixels, rendered_ns, geometry_key):
        try:
            canvas = self.resize(pixels)
        except ValueError as error:
            return self.unknown(str(error), pixels)
        if self.last_ns is not None and rendered_ns <= self.last_ns:
            return self.unknown("duplicate or invalid frame timestamp", canvas)
        if self.last_ns is None or geometry_key != self.geometry_key or rendered_ns-self.last_ns > MAX_GAP_S*SECOND:
            self.lives.reset()
        result, review = self.observe_scene(canvas, rendered_ns, geometry_key)
        if result["reason"] == "settings menu open":
            self.lives.reset()
            return result, review
        health = self.lives.observe(canvas, rendered_ns, result.get("round_control") in ("speed_normal", "speed_fast"))
        if health.get("status") == "urgent":
            result.pop("route", None)
            result.pop("remaining_px", None)
        result.update(health)
        if health.get("status") == "urgent" and "alignment_px" not in result:
            gear = self.config.get("settings_anchor")
            if gear is not None:
                x,y,w,h = self.config["anchors"][gear]
                patch = self.background[y:y+h,x:x+w]
                search = canvas[:min(canvas.shape[0], y+h+45)]
                _, score, _, (u,v) = cv2.minMaxLoc(cv2.matchTemplate(search, patch, cv2.TM_CCOEFF_NORMED))
                if score >= .90 and cv2.absdiff(search[v:v+h,u:u+w], patch).mean() < 18:
                    result["settings_point"] = (u+w//2,v+h//2)
        return result, review

    def observe_scene(self, canvas, rendered_ns, geometry_key):
        if (self.last_ns is None or rendered_ns - self.last_ns > MAX_GAP_S * SECOND
                or geometry_key != self.geometry_key):
            for route in self.routes:
                route.reset()
            self.guide_until_ns = 0
        self.last_ns = rendered_ns
        self.geometry_key = geometry_key
        landmarks = self.landmarks.match(canvas)
        alignment = landmarks.offset
        details = {"anchor_scores": landmarks.scores, "map_anchors": landmarks.inliers}
        if alignment is None:
            self.alignment = None
            result, review = self.unknown(landmarks.reason, canvas, **details)
            if pause_controls_visible(canvas, self.pause_controls):
                result.update(status="waiting", reason="settings menu open")
                for route in self.routes:
                    route.reset()
            return result, review
        if alignment != self.alignment:
            for route in self.routes:
                route.reset()
        self.alignment = alignment
        details["alignment_px"] = alignment
        dx, dy = alignment
        if dx or dy:
            canvas = cv2.warpAffine(canvas, np.float32([[1, 0, -dx], [0, 1, -dy]]),
                                    (self.width, self.height), borderMode=cv2.BORDER_REPLICATE)
        details["round"] = self.read_round(canvas)
        control, point = speed_state(canvas)
        details["round_control"] = control
        if point is not None:
            details["round_control_point"] = (point[0] + dx, point[1] + dy)
        if control == "round_ready":
            self.guide_until_ns = rendered_ns + SECOND // 2
        elif control in ("speed_normal", "speed_fast"):
            self.guide_until_ns = 0
        elif self.between_rounds(canvas):
            self.guide_until_ns = rendered_ns + SECOND // 2
        if rendered_ns <= self.guide_until_ns:
            for route in self.routes:
                route.reset()
            return {"status": "waiting", "reason": "round start button visible" if control == "round_ready" else "between-round path arrows", "tracks": [],
                    **details}, canvas
        results = []
        for index, route in enumerate(self.routes, 1):
            result = route.observe(canvas, rendered_ns, alignment, details["round"])
            result["route"] = index
            distances = [t["remaining_px"] for t in result["tracks"] if t["risk"] == result["status"]]
            if "queue" in result["reason"]:
                distances.append(result["queue_remaining_px"])
            if distances:
                result["remaining_px"] = min(distances)
            results.append(result)
        priority = {"observing": 0, "unknown": 1, "warning": 2, "urgent": 3}
        winner = max(results, key=lambda r: (priority[r["status"]], -r.get("remaining_px", float("inf"))))
        combined = {**details, **winner}
        if len(results) > 1:
            combined["routes"] = [{k:v for k,v in r.items() if k != "tracks"} for r in results]
            combined["tracks"] = [dict(t, route=r["route"]) for r in results for t in r["tracks"]]
        return combined, canvas

    def read_round(self, canvas):
        gear = self.config.get("settings_anchor")
        if gear is None:
            return None
        x, y, _, _ = self.config["anchors"][gear]
        if x < 110 or y+36 > canvas.shape[0]:
            return None
        hud = canvas[y+10:y+36, x-110:x-3]
        mask = cv2.inRange(hud, (180,180,180), (255,255,255))
        boxes = sorted((tuple(s[:4]) for s in cv2.connectedComponentsWithStats(mask)[2][1:]
                        if 3 <= s[2] <= 16 and 12 <= s[3] <= 23), reverse=True)
        chars = []
        edge = mask.shape[1]
        for left, top, width, height in boxes:
            if edge-left-width > 9:
                break
            glyph = cv2.resize(mask[top:top+height,left:left+width], (14,22))
            errors = [cv2.absdiff(glyph, ref).mean() for ref in self.round_digits]
            for index, ref in self.round_variants:
                errors[index] = min(errors[index], cv2.absdiff(glyph, ref).mean())
            best, second = np.argsort(errors)[:2]
            if errors[best] > 48 or errors[second]-errors[best] < 4:
                return None
            chars.append("0123456789/"[best])
            edge = left
        parts = "".join(reversed(chars)).split("/")
        if len(parts) > 2 or not all(s.isdigit() and 1 <= len(s) <= 4 and not s.startswith("0") for s in parts):
            return None
        return int(parts[0]) or None

    def annotate(self, canvas, result):
        image = canvas.copy()
        color = {"urgent": (60, 65, 255), "warning": (45, 200, 255),
                 "observing": (90, 220, 115), "waiting": (185, 185, 185),
                 "unknown": (185, 185, 185)}[result["status"]]
        if "alignment_px" in result:
            for index, (route, info) in enumerate(zip(self.routes, result.get("routes", [result] * len(self.routes))), 1):
                cv2.polylines(image, [route.path.astype(np.int32)], False, (255, 235, 85), 2)
                cv2.polylines(image, [route.final_path], False, (45, 150, 255), 2)
                for path, section in zip(route.section_paths, info.get("path_sections", [])):
                    if section["obscured"]:
                        cv2.polylines(image, [path], False, (230, 70, 220), 5)
                end = tuple(route.path[-1].astype(int))
                cv2.circle(image, end, 8, (75, 70, 255), 2)
                if len(self.routes) > 1:
                    cv2.putText(image, f"E{index}", end, 0, .55, (255,255,255), 2)
        for row in result["tracks"]:
            x, y, w, h = row["box"]
            ink = color if row["eta_s"] is not None or row.get("trigger") else (190, 190, 190)
            cv2.rectangle(image, (x, y), (x + w, y + h), ink, 1)
            if len(row["points"]) > 1:
                cv2.polylines(image, [np.asarray(row["points"], dtype=np.int32)], False, ink, 2)
            label = f"#{row['id']}" if row["eta_s"] is None else f"#{row['id']} {row['eta_s']:.2f}s"
            if row.get("trigger"):
                label = f"#{row['id']} NEAR" if row["eta_s"] is None else label
            if row["appearance"] == "fortified regrow ceramic":
                label += " CERAMIC"
            elif row["appearance"] == "lead":
                label += " LEAD"
            elif row["appearance"] == "camo green":
                label += " CAMO"
            elif row["appearance"] in ("BFB", "ZOMG", "MOAB", "DDT"):
                label += " " + row["appearance"]
            elif row["appearance"] and not row["large"]:
                label += " " + row["appearance"].upper()
            if "route" in row:
                label = f"E{row['route']} {label}"
            cv2.putText(image, label, (x, max(12, y - 4)), cv2.FONT_HERSHEY_SIMPLEX, .43, ink, 1)
        cv2.rectangle(image, (5, image.shape[0] - 30), (min(650, image.shape[1] - 5), image.shape[0]), (20, 20, 20), -1)
        round_label = f"R{result['round']}  " if result.get("round") else ""
        if result.get("route") and len(self.routes) > 1 and result["status"] in ("urgent", "warning"):
            round_label += f"E{result['route']} "
            if "remaining_px" in result:
                round_label += f"{result['remaining_px']:.0f}px "
        cv2.putText(image, f"{round_label}{result['status'].upper()}  {result['reason']}", (15, image.shape[0] - 9),
                    cv2.FONT_HERSHEY_SIMPLEX, .49, color, 1, cv2.LINE_AA)
        return image
