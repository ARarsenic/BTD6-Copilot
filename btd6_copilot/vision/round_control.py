"""Read the start/normal/fast control in the bottom-right gameplay HUD."""

from functools import lru_cache

import cv2

from ..common import load_image
from ..paths import HUD_TEMPLATES


@lru_cache(maxsize=1)
def templates():
    result = {}
    for name in ("round_ready", "speed_normal", "speed_fast"):
        template = load_image(HUD_TEMPLATES / (name + ".png"))
        result[name] = [cv2.resize(template, None, fx=s, fy=s) for s in (.9, 1., 1.1)]
    return result


def speed_state(image):
    h, w = image.shape[:2]
    x, y = w*9//10, h*4//5
    search = image[y:, x:]
    matches = []
    for state, variants in templates().items():
        best = (1., None)
        for template in variants:
            errors = cv2.matchTemplate(search, template, cv2.TM_SQDIFF_NORMED)
            score, _, (u, v), _ = cv2.minMaxLoc(errors)
            if score < best[0]:
                th, tw = template.shape[:2]
                best = score, (x+u+tw//2, y+v+th//2)
        matches.append((*best, state))
    first, second = sorted(matches, key=lambda match: match[0])[:2]
    if first[0] > .018 or second[0] - first[0] < .008:
        return "unknown", None
    return first[2], first[1]
