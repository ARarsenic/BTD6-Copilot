"""Menu-driven restore for calibrated maps."""

import json
import re

import cv2
import numpy as np
from ..paths import MAPS


def map_key(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def map_position(map_name):
    catalog = json.loads((MAPS / "btd6_maps_by_difficulty.json").read_text("utf-8-sig"))
    wanted = map_key(map_name)
    page = 0
    for names in catalog.values():
        # A difficulty's last page keeps its empty slots.
        for start in range(0, len(names), 6):
            for slot, name in enumerate(names[start:start + 6]):
                if map_key(name) == wanted:
                    return page, slot
            page += 1
    return None


class SaveLoad:
    def __init__(self, map_name, card=None):
        folder = MAPS / "monkey_meadow"
        position = map_position(map_name)
        if position is None:
            raise ValueError(f"Map missing from the ordered map catalog: {map_name}")
        self.page, self.slot = position
        with np.load(folder / "sl_meadow_zh.npz") as data:
            self.templates = {name: data[name] for name in
                              ("home", "play", "saved_tile", "disk")}
            if map_key(map_name) == "monkeymeadow":
                self.templates["card"] = data["meadow"]
        if card is not None:
            self.templates["card"] = cv2.imdecode(np.fromfile(card, np.uint8), cv2.IMREAD_COLOR)
            if self.templates["card"] is None:
                raise ValueError(f"Invalid map card: {card}")
        self.stage = "home"
        self.previous = None

    @staticmethod
    def page_dots(image):
        # The dot strip is centered under the map cards. Find both the dark
        # interiors and the single blue selection before indexing from the left.
        height, width = image.shape[:2]
        top = height // 2 + 68
        strip = image[top:top+90, width//4:3*width//4]
        dark = cv2.inRange(strip, (9, 5, 0), (37, 26, 18))
        blue = cv2.inRange(strip, (235, 140, 45), (255, 179, 84))
        dots = []
        for selected, mask in ((False, dark), (True, blue)):
            _, _, stats, centers = cv2.connectedComponentsWithStats(mask)
            for (_, _, w, h, area), (x, y) in zip(stats[1:], centers[1:]):
                if 7 <= w <= 13 and 7 <= h <= 13 and area >= .58*w*h:
                    dots.append((round(x)+width//4, round(y)+top, selected))
        for _, y, selected in dots:
            if not selected:
                continue
            row = sorted(d for d in dots if abs(d[1]-y) <= 2)
            if (len(row) >= 6 and sum(d[2] for d in row) == 1
                    and abs(row[0][0]+row[-1][0]-width) <= 4
                    and all(16 <= b[0]-a[0] <= 21 for a,b in zip(row, row[1:]))):
                return row
        return []

    def locate(self, image, name, x, y, margin=20):
        # Coordinates are centers on the 960-wide reference canvas. Search a
        # neighborhood to tolerate menu animation and different HUD margins.
        y += (image.shape[0] - 540) // 2
        template = self.templates[name]
        h, w = template.shape[:2]
        left, top = max(0, x-w//2-margin), max(0, y-h//2-margin)
        patch = image[top:y+h//2+margin+2, left:x+w//2+margin+2]
        if patch.shape[0] < h or patch.shape[1] < w:
            return None
        scales = (1., 1.07) if name in ("card", "saved_tile") else (1.,)
        for scale in scales:
            ref = template if scale == 1 else cv2.resize(template, None, fx=scale, fy=scale)
            h, w = ref.shape[:2]
            if patch.shape[0] < h or patch.shape[1] < w:
                continue
            scores = cv2.matchTemplate(patch, ref, cv2.TM_CCOEFF_NORMED)
            _, score, _, (u, v) = cv2.minMaxLoc(scores)
            if score >= .90 and cv2.absdiff(patch[v:v+h,u:u+w], ref).mean() < 22:
                return left+u+w//2, top+v+h//2
        return None

    def next_action(self, image, observation, expected_round):
        target = None
        action = self.stage
        # Menus scale with client height and remain centered horizontally.
        # Put 16:10 controls into the 960x540 template coordinate system.
        is_16x10 = image.shape[:2] == (600, 960) and action != "restore"
        if is_16x10:
            scaled = cv2.resize(image, (864, 540), interpolation=cv2.INTER_AREA)
            image = cv2.copyMakeBorder(scaled, 0, 0, 48, 48, cv2.BORDER_CONSTANT)
        if action == "home":
            target = self.locate(image, "home", 422, 420)
        elif action == "play":
            target = self.locate(image, "play", 480, 480, 50)
        elif action in ("page", "map"):
            dots = self.page_dots(image)
            if self.page < len(dots):
                px, py, selected = dots[self.page]
                if action == "page":
                    target = (px, py)
                elif selected:
                    col, row = self.slot % 3, self.slot // 3
                    x, y = 266 + 211*col, 135 + 155*row
                    if self.locate(image, "saved_tile", x-75, y-41, 18):
                        if "card" not in self.templates or self.locate(image, "card", x, y):
                            target = (x, y)
        elif action == "save":
            target = self.locate(image, "disk", 300, 482, 52)
        elif action == "restore" and "alignment_px" in observation and observation.get("round"):
            action = "restored" if observation["round"] == expected_round else "wrong_round"
            target = (0, 0)
        # Wait for a second image with the same control in the same place.
        if is_16x10 and target is not None:
            x, y = target
            target = (round((x-48)/.9), round(y/.9))
        key = (action, target)
        # The large play button bobs vertically on the home screen.
        dy_limit = 14 if action == "play" else 2
        stable = (target is not None and self.previous is not None
                  and self.previous[0] == action and self.previous[1] is not None
                  and abs(target[0]-self.previous[1][0]) <= 2
                  and abs(target[1]-self.previous[1][1]) <= dy_limit)
        self.previous = key
        return (action, target) if stable else None

    def advance(self, action):
        self.previous = None
        self.stage = {"home": "play", "play": "page", "page": "map",
                      "map": "save", "save": "restore"}[action]
