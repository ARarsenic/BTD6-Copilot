"""Classify compact road contours against the supplied transparent game sprites."""

from functools import lru_cache
from ..paths import BLOON_SPRITES

import cv2
import numpy as np


@lru_cache(maxsize=1)
def sprite_library():
    root = BLOON_SPRITES
    names, colors, masks, ratios = [], [], [], []
    for base in ("Red", "Blue", "Green", "Yellow", "Pink", "Purple", "Black",
                 "White", "Zebra", "Rainbow", "Lead"):
        for suffix in ("", "Camo", "Regrow", "RegrowCamo"):
            rgba = cv2.imread(str(root / f"{base}{suffix}.png"), cv2.IMREAD_UNCHANGED)
            if rgba is None or rgba.ndim != 3 or rgba.shape[2] != 4:
                raise ValueError(f"Invalid bloon sprite: {base}{suffix}")
            x, y, w, h = cv2.boundingRect((rgba[:, :, 3] > 128).astype(np.uint8))
            model = cv2.resize(rgba[y:y+h, x:x+w], (16, 20), interpolation=cv2.INTER_AREA)
            masks.append(model[:, :, 3] >= 245)
            colors.append(model[:, :, :3].astype(np.int16))
            ratios.append(w / h)
            names.append(" ".join(word for word in ("regrow" if "Regrow" in suffix else "",
                                                    "camo" if "Camo" in suffix else "",
                                                    base.lower()) if word))
    return names, np.stack(colors), np.stack(masks), np.array(ratios)


def classify_sprite(patch):
    names, colors, masks, ratios = sprite_library()
    h, w = patch.shape[:2]
    sample = cv2.resize(patch, (16, 20), interpolation=cv2.INTER_AREA).astype(np.int16)
    errors = np.abs(colors - sample).mean(axis=3)
    scores = (errors * masks).sum(axis=(1, 2)) / masks.sum(axis=(1, 2))
    scores += 35 * np.abs(np.log((w / h) / ratios))
    best, runner_up = np.argsort(scores)[:2]
    if scores[best] <= 28 and scores[runner_up] - scores[best] >= 4:
        return names[best]
    return None


@lru_cache(maxsize=1)
def queue_markers():
    names, colors, _, _ = sprite_library()
    return [color[3:12, 4:13].astype(np.uint8) for name, color in zip(names, colors)
            if " " not in name]
