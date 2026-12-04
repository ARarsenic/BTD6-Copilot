"""Read the lives HUD relative to its heart, including the blue shield counter."""

from ..paths import HUD_TEMPLATES

import cv2
import numpy as np


class LivesHUD:
    def __init__(self, digits, scale):
        self.digits = digits[:10]
        atlas = cv2.imread(str(HUD_TEMPLATES / "life_digits.png"), cv2.IMREAD_GRAYSCALE)
        self.life_digits = np.hsplit(atlas, 10)
        zeros = cv2.imread(str(HUD_TEMPLATES / "life_zero_16x9.png"), cv2.IMREAD_GRAYSCALE)
        self.zero_variants = np.hsplit(zeros, zeros.shape[1]//14) if scale < 1 else []
        self.scale = scale
        self.icons = []
        for kind in ("heart", "shield"):
            src = cv2.imread(str(HUD_TEMPLATES / f"life_{kind}.png"))
            self.icons.append((kind, cv2.resize(src, None, fx=scale, fy=scale)))
        self.reset()

    def reset(self):
        self.previous = self.baseline = None
        self.alert_until = 0
        self.last_read = None
        self.same_since = None
        self.anchor = None
        self.anchor_kind = None
        self.anchor_since = None
        self.anchor_frames = 0
        self.shield_evidence = None

    def observe(self, canvas, stamp, running=False):
        evidence = self.shield_evidence
        if evidence and (not running or stamp - evidence[0] > 1_000_000_000):
            evidence = self.shield_evidence = None
        icon = self.locate(canvas)
        if icon is None:
            self.reset()
            self.shield_evidence = evidence
            return {"lives": None, "shield": None, "life_hud": "missing"}
        kind, x, y = icon
        if evidence and max(abs(x-evidence[1]), abs(y-evidence[2])) > 2:
            evidence = self.shield_evidence = None
        if kind != self.anchor_kind or max(abs(a-b) for a,b in zip(self.anchor, (x,y))) > 2:
            # Sliding upgrade panels resample digits at fractional positions.
            # Never compare readings across that layout transition.
            self.reset()
            self.shield_evidence = evidence
            self.anchor = (x,y)
            self.anchor_kind = kind
            self.anchor_since = stamp
        self.anchor_frames += 1
        if self.anchor_frames < 3 or stamp-self.anchor_since < 150_000_000:
            return {"lives": None, "shield": None, "life_hud": "settling"}
        life, shield = current = self.read(canvas, icon)
        details = {"lives": life, "shield": shield}
        # Losing the last shield point replaces the shield icon with a heart.
        # Its animation can briefly hide both icons and the life digits.
        if running and kind == "heart" and evidence:
            self.alert_until = stamp + 500_000_000
            details.update(status="urgent", reason="lives or shield decreased",
                           previous_lives=evidence[3], previous_shield=evidence[4])
            self.shield_evidence = None
        if life is None:
            if stamp <= self.alert_until:
                details.update(status="urgent", reason="lives or shield decreased")
            if self.last_read is not None and stamp-self.last_read > 400_000_000:
                self.reset()
            return details
        self.last_read = stamp
        if self.baseline:
            old, bonus = self.baseline
            if life < old or (life == old and shield is not None and bonus is not None and shield < bonus):
                self.alert_until = stamp + 500_000_000
                details["previous_lives"], details["previous_shield"] = self.baseline
                self.baseline = current
        # An unreadable bonus must not replace the last confirmed numeric
        # shield baseline while the underlying lives remain unchanged.
        baseline_value = current
        if shield is None and self.baseline and life == self.baseline[0]:
            baseline_value = life, self.baseline[1]
        if current != self.previous:
            self.same_since = stamp
        elif self.baseline is None or current == self.baseline or stamp-self.same_since >= 500_000_000:
            self.baseline = baseline_value
        self.previous = current
        if running and kind == "shield" and shield and self.baseline == current:
            self.shield_evidence = stamp, x, y, life, shield
        if stamp <= self.alert_until:
            details.update(status="urgent", reason="lives or shield decreased")
        return details

    def number(self, mask, shield=False):
        boxes = sorted(tuple(s[:4]) for s in cv2.connectedComponentsWithStats(mask)[2][1:]
                       if s[4] >= 3)
        text, edge = "", None
        for x, y, w, h in boxes:
            if edge is not None and x-edge > 5:
                break
            if not text and x > 6:
                return None
            if h <= 5 and text and y >= mask.shape[0]//2:
                edge = x+w  # thousands separator
                continue
            if h < 7 or w > 12 or h > 15 or x+w >= mask.shape[1]:
                return None
            glyph = cv2.resize(mask[y:y+h,x:x+w], (14,22))
            errors = [cv2.absdiff(glyph, ref).mean() for ref in self.digits]
            if not shield:
                errors = [min(error, cv2.absdiff(glyph, ref).mean())
                          for error, ref in zip(errors, self.life_digits)]
                for zero in self.zero_variants:
                    errors[0] = min(errors[0], cv2.absdiff(glyph, zero).mean())
            i, j = np.argsort(errors)[:2]
            if errors[i] > (78 if shield else 65) or errors[j]-errors[i] < 3:
                return None
            text += str(i)
            edge = x+w
        return int(text) if text else None

    def locate(self, canvas):
        band = canvas[:80]
        for kind, template in self.icons:
            _, score, _, (x,y) = cv2.minMaxLoc(cv2.matchTemplate(band, template, cv2.TM_CCOEFF_NORMED))
            h,w = template.shape[:2]
            if score < .88 or cv2.absdiff(band[y:y+h,x:x+w],template).mean() > 16:
                continue
            return kind, x, y
        return None

    def read(self, canvas, icon=None):
        icon = icon or self.locate(canvas)
        if icon is None:
            return None, None
        kind, x, y = icon
        def crop(dx,dy,width,height):
            a,b,c,d = (round(v*self.scale) for v in (dx,dy,dx+width,dy+height))
            return canvas[y+b:y+d,x+a:x+c]
        patch = crop(37 if kind=="shield" else 34, 5, 89, 17)
        if not patch.size:
            return None, None
        life = self.number(cv2.inRange(patch,(175,175,175),(255,255,255)))
        shield = 0
        if kind == "shield":
            patch = crop(8,29,24,12).astype(np.int16)
            if not patch.size:
                return None, None
            b,g,r = cv2.split(patch)
            mask = ((b-r>85) & (b-g>45) & (b>175)).astype(np.uint8)*255
            shield = self.number(mask, True)
        return life, shield
