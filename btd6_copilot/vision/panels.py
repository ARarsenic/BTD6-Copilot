"""Locate the close button on an open tower upgrade card."""

from ..paths import HUD_TEMPLATES

import cv2
import numpy as np


class UpgradePanel:
    def __init__(self):
        with np.load(HUD_TEMPLATES / "upgrade_panel.npz") as data:
            self.templates = {
                height: tuple(data[f"{name}{height}"]
                              for name in ("close", "info"))
                for height in (540, 600)
            }

    @staticmethod
    def match(region, template):
        scores = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        h, w = template.shape[:2]
        if score >= .87 and cv2.absdiff(region[y:y+h, x:x+w], template).mean() < 21:
            return x+w//2, y+h//2
        return None

    def locate(self, image):
        height, width = image.shape[:2]
        if width != 960 or height not in self.templates:
            return None
        close, info = self.templates[height]
        scale = height/540
        for left, right in ((148, 238), (758, 835)):
            point = self.match(image[20:83, left:right], close)
            if point:
                x, y = left+point[0], 20+point[1]
                ix, iy = x-round(164*scale), y+round(41*scale)
                if ix >= 18 and self.match(image[iy-18:iy+19, ix-18:ix+19], info):
                    return x, y
        return None
