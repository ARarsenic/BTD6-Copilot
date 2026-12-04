"""Independent tracking, queue detection and risk estimates for one exit."""

from collections import deque
from dataclasses import asdict, dataclass, field
from math import hypot
from statistics import median

import cv2
import numpy as np

from ..common import SECOND, load_image
from ..paths import BLOON_TEMPLATES
from ..vision.sprites import classify_sprite, queue_markers
from ..vision.visibility import CorridorVisibility


MAX_GAP_S = 0.30
DENSE_ROUNDS = (40, 63, 76, 78, 98)
CERAMICS = ("ceramic", "fortified regrow ceramic")
ROUND_TARGETS = {
    24: ("camo green",), 25: ("purple",), 28: ("lead",), 30: ("lead",),
    33: ("camo red", "camo yellow"), 40: ("MOAB",), 80: ("ZOMG",),
    63: CERAMICS, 76: CERAMICS, 78: CERAMICS, 98: ("ZOMG", "BFB", "MOAB", *CERAMICS),
}


MAX_SPEED = 950


@dataclass
class Candidate:
    x: float
    y: float
    progress: float
    box: tuple[int, int, int, int]
    appearance: str | None = None
    path_distance: float = 0.0
    large: bool = False
    hull_match: bool = False


@dataclass
class Track:
    id: int
    points: deque = field(default_factory=lambda: deque(maxlen=6))
    trusted: tuple[float, float] | None = None
    recovered: bool = False

    def estimate(self):
        if len(self.points) < 3:
            return None
        start, first = self.points[0]
        end, last = self.points[-1]
        points = list(self.points)
        steps = [b.progress - a.progress for (_, a), (_, b) in zip(points, points[1:])]
        if (end - start < .045 or last.progress - first.progress < 10
                or sum(delta > 2 for delta in steps) < 2):
            return None
        velocities = []
        for i, (t, point) in enumerate(points):
            for u, other in points[i + 1:]:
                velocities.append((other.progress - point.progress) / (u - t))
        speed = median(velocities)
        if not 25 <= speed <= MAX_SPEED:
            return None
        error = median(abs(point.progress - (last.progress - (end - t) * speed))
                       for t, point in self.points)
        if min(steps) < -4 or error > 8:
            return None
        travel = sum(hypot(a.x - b.x, a.y - b.y)
                     for (_, a), (_, b) in zip(points, points[1:]))
        if last.progress - first.progress < .55 * travel:
            return None
        return speed, max(0.0, 1 - error / 16)


class BloonTemplates:
    def __init__(self):
        self.ddt_template = load_image(BLOON_TEMPLATES / "ddt_hull.png")
        self.exit_templates = []
        self.route_templates = {}
        for name, filename in (("DDT", "ddt_hull.png"), ("BFB", "bfb_hull.png"),
                               ("BFB", "bfb_fin.png"), ("ZOMG", "zomg_nose.png"),
                               ("MOAB", "moab_band.png")):
            exemplar = self.ddt_template if name == "DDT" else load_image(BLOON_TEMPLATES / filename)
            h, w = exemplar.shape[:2]
            half = int(min(w, h) / 2 ** 1.5)
            for angle in range(0, 360, 30):
                transform = cv2.getRotationMatrix2D((w//2, h//2), angle, 1)
                rotated = cv2.warpAffine(exemplar, transform, (w,h))
                core = rotated[h//2-half:h//2+half, w//2-half:w//2+half]
                if filename in ("ddt_hull.png", "bfb_hull.png"):
                    self.exit_templates.append((name, cv2.resize(core, (half, half), interpolation=cv2.INTER_AREA)))
                if name != "DDT":
                    template = cv2.resize(core, None, fx=1/3, fy=1/3, interpolation=cv2.INTER_AREA)
                    self.route_templates.setdefault(name, []).append(template)
        self.hull_core_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
        self.ceramic_template = load_image(BLOON_TEMPLATES / "fortified_regrow_ceramic.png")
        self.ceramic_shell = load_image(BLOON_TEMPLATES / "ceramic_shell.png")
        self.small_templates = {kind: load_image(BLOON_TEMPLATES / file)
                                for kind, file in (("lead", "lead_bloon.png"), ("camo green", "camo_green.png"))}


ROUTE_FIELDS = ("path", "corridor_radius_px", "urgent_distance_px", "bad_approach_path")


def map_routes(config):
    if "routes" in config:
        if not config["routes"]:
            raise ValueError("A map needs at least one exit route.")
        return config["routes"]
    return [{key: config[key] for key in ROUTE_FIELDS if key in config}]


class ExitRoute:
    def __init__(self, config, background, templates):
        self.config = config
        self.templates = templates
        self.near_exit = config.get("near_exit")
        self.height, self.width = background.shape[:2]
        self.path = np.asarray(config["path"], dtype=np.float32)
        if (self.path.ndim != 2 or self.path.shape[1] != 2 or len(self.path) < 2
                or not np.all((self.path >= 0) & (self.path < (self.width, self.height)))):
            raise ValueError("The exit path needs two or more client points inside the reference.")
        self.vectors = np.diff(self.path, axis=0)
        self.lengths = np.linalg.norm(self.vectors, axis=1)
        if np.any(self.lengths <= 0):
            raise ValueError("The exit path must have distinct consecutive points.")
        if config["corridor_radius_px"] <= 0 or config["urgent_distance_px"] <= 0:
            raise ValueError("Path radius and final-section distance must be positive.")
        self.offsets = np.r_[0, np.cumsum(self.lengths)]
        urgent_start = max(0, float(self.offsets[-1]) - config["urgent_distance_px"])
        self.final_path = self.path_between(urgent_start, self.offsets[-1])
        radius = config["corridor_radius_px"]
        fx, fy, fw, fh = cv2.boundingRect(self.final_path)
        margin = radius + 22
        self.exit_roi = (slice(max(0, fy-margin), fy+fh+margin),
                         slice(max(0, fx-margin), fx+fw+margin))
        self.exit_background = cv2.resize(background[self.exit_roi], None, fx=.5, fy=.5,
                                          interpolation=cv2.INTER_AREA)
        mask = np.zeros((self.height, self.width), np.uint8)
        cv2.polylines(mask, [self.path.astype(np.int32)], False, 255, 2 * radius)
        x, y, w, h = cv2.boundingRect(mask)
        self.x, self.y, self.w, self.h = x, y, w, h
        self.mask = mask[y:y + h, x:x + w]
        self.baseline = background[y:y + h, x:x + w]
        self.visibility = CorridorVisibility(self.mask, (x, y), self.path, self.offsets, urgent_start,
                                             config.get("visibility", {}))
        self.section_paths = [self.path_between(start, end)
                              for start, end, _ in self.visibility.sections]
        self.bad_path = np.asarray(config.get("bad_approach_path", []) + config["path"], dtype=np.float32)
        lengths = np.linalg.norm(np.diff(self.bad_path, axis=0), axis=1)
        if np.any(lengths <= 0):
            raise ValueError("BAD approach path needs distinct consecutive points.")
        offsets = np.r_[0, np.cumsum(lengths)]
        self.bad_offsets = offsets - offsets[len(self.bad_path) - len(self.path)]
        mask = np.zeros((self.height, self.width), np.uint8)
        cv2.polylines(mask, [self.bad_path.astype(np.int32)], False, 255, 2 * radius)
        bx, by, bw, bh = cv2.boundingRect(mask)
        self.bad_region = (bx, by, bw, bh)
        self.bad_mask = mask[by:by+bh, bx:bx+bw]
        projection = CorridorVisibility(self.bad_mask, (bx, by), self.bad_path, offsets, 0, {})
        self.bad_progress = projection.progress + self.bad_offsets[0]
        self.queue_steps = np.arange(0, self.offsets[-1], 8)
        centers = np.column_stack([np.interp(self.queue_steps, self.offsets, axis) for axis in self.path.T])
        tangent = np.gradient(centers, axis=0)
        normal = tangent[:, ::-1] * [-1, 1] / np.linalg.norm(tangent, axis=1)[:, None]
        samples = np.rint(centers[:, None, :] + normal[:, None, :] * np.arange(-10, 11, 2)[None, :, None]).astype(int)
        self.queue_x = samples[:,:,0].clip(0, self.width-1)
        self.queue_y = samples[:,:,1].clip(0, self.height-1)
        self.queue_background = background[self.queue_y,self.queue_x]
        self.queue_history = None
        self.kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        self.tracks = []
        self.next_id = 1
        self.previous_observation = None
        self.hull_evidence = []
        self.bad_only = False
        self.bad_approach = None
        self.visibility_history = deque()

    def reset(self):
        self.queue_history = self.previous_observation = self.bad_approach = None
        self.tracks.clear()
        self.hull_evidence.clear()
        self.visibility_history.clear()
        self.bad_only = False

    def path_between(self, start, end):
        interior = self.offsets[(self.offsets > start) & (self.offsets < end)]
        progress = np.r_[start, interior, end]
        return np.column_stack([np.interp(progress, self.offsets, axis)
                                for axis in self.path.T]).round().astype(np.int32)

    def project(self, x, y):
        displacement = (x, y) - self.path[:-1]
        fraction = np.clip(np.sum(displacement * self.vectors, axis=1) / self.lengths**2, 0, 1)
        distance = np.linalg.norm(displacement - fraction[:, None] * self.vectors, axis=1)
        i = int(np.argmin(distance))
        return float(self.offsets[i] + fraction[i] * self.lengths[i]), float(distance[i])

    def detect(self, canvas):
        x, y, w, h = self.x, self.y, self.w, self.h
        pixel_change = cv2.absdiff(canvas[y:y + h, x:x + w], self.baseline).max(axis=2)
        mask = cv2.bitwise_and((pixel_change >= 42).astype(np.uint8) * 255, self.mask)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self.kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, self.kernel)
        sections = self.visibility.measure(mask)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        candidates = []
        for contour in contours:
            left, top, width, height = cv2.boundingRect(contour)
            area = cv2.contourArea(contour)
            if not (width >= 11 and height >= 12 and .45 <= width / height <= 2.2
                    and 90 <= area <= 2100 and area >= .34 * width * height):
                continue
            px, py = x + left + width / 2, y + top + height / 2
            progress, distance = self.project(px, py)
            if (distance <= self.config["corridor_radius_px"]
                    and not sections[self.visibility.indices_for(progress)]["obscured"]):
                appearance = None
                if 12 <= width <= 52 and 14 <= height <= 50 and area >= .48 * width * height:
                    appearance = classify_sprite(canvas[y+top:y+top+height, x+left:x+left+width])
                if (appearance is None and self.near_exit and .50 <= width / height <= 1.35 and area >= .48 * width * height
                        and area <= 1000):
                    hue_patch = canvas[y + top:y + top + height, x + left:x + left + width]
                    appearance = self.bloon_color(hue_patch)
                if appearance is None and 18 <= width <= 42 and 22 <= height <= 48:
                    # Find the metal seams and highlight inside a possibly clipped
                    # contour. Plain grey road tiles and projectiles lack this pattern.
                    roi = canvas[max(0,y+top-3):y+top+height+3, max(0,x+left-3):x+left+width+3]
                    for kind, template in self.templates.small_templates.items():
                        th, tw = template.shape[:2]
                        if roi.shape[0] < th or roi.shape[1] < tw:
                            continue
                        scores = cv2.matchTemplate(roi, template, cv2.TM_CCOEFF_NORMED)
                        _, score, _, (u, v) = cv2.minMaxLoc(scores)
                        if score >= .84 and cv2.absdiff(roi[v:v+th,u:u+tw], template).mean() < 15:
                            appearance = kind
                            break
                candidates.append(Candidate(px, py, progress,
                                            (x + left, y + top, width, height), appearance, distance))
        candidates.extend(self.large_candidates(canvas, mask))
        ceramics = self.ceramic_candidates(canvas, mask)
        if ceramics:
            candidates = [p for p in candidates if p.large or not any(
                hypot(p.x - c.x, p.y - c.y) < 18 for c in ceramics)]
            candidates.extend(ceramics)
        return candidates, sections

    def ceramic_candidates(self, canvas, changed):
        # The crown stays visible on overlapping sprites even when their
        # combined silhouette is too wide for a single-bloon contour.
        region = canvas[self.y:self.y + self.h, self.x:self.x + self.w]
        gold = cv2.inRange(cv2.cvtColor(region, cv2.COLOR_BGR2HSV),
                           (17, 145, 140), (35, 255, 255))
        gold = cv2.bitwise_and(gold, changed)
        if cv2.countNonZero(gold) < 30:
            return []
        x, y, w, h = cv2.boundingRect(gold)
        candidates = []
        for kind, template in (("ceramic", self.templates.ceramic_shell),
                               ("fortified regrow ceramic", self.templates.ceramic_template)):
            candidates.extend(self.match_ceramic(canvas, changed, (x,y,w,h), kind, template))
        return candidates

    def match_ceramic(self, canvas, changed, bounds, kind, template):
        x,y,w,h = bounds
        th, tw = template.shape[:2]
        left, top = max(0, self.x + x - tw), max(0, self.y + y - th)
        search = canvas[top:self.y+y+h+th, left:self.x+x+w+tw]
        if search.shape[0] < th or search.shape[1] < tw:
            return []
        scores = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
        candidates = []
        while True:
            _, score, _, (u, v) = cv2.minMaxLoc(scores)
            if score < .85:
                break
            scores[max(0,v-th//2):v+th//2+1, max(0,u-tw//2):u+tw//2+1] = -1
            if kind == "ceramic" and cv2.absdiff(search[v:v+th,u:u+tw], template).mean() > 22:
                continue
            px, py = left + u + tw / 2, top + v + th / 2
            progress, distance = self.project(px, py)
            i, j = round(py - self.y), round(px - self.x)
            if (distance <= self.config["corridor_radius_px"] and 0 <= i < self.h
                    and 0 <= j < self.w and changed[i, j]):
                candidates.append(Candidate(px, py, progress, (left+u, top+v, tw, th),
                                            kind, distance))
        return candidates

    def large_candidates(self, canvas, changed):
        # Work inside the road corridor. Joined hulls are one threat, measured
        # at their leading edge along the configured path, including on bends.
        patch = canvas[self.y:self.y + self.h, self.x:self.x + self.w]
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        candidates = []
        for name, low, high in (("dark hull", (0, 0, 0), (179, 255, 85)),
                                ("purple hull", (128, 95, 40), (165, 255, 255))):
            hull = cv2.bitwise_and(cv2.inRange(hsv, low, high), changed)
            # Closing can join dozens of spike piles into one long moving
            # contour. A dark hull also has a solid interior before closing.
            core = cv2.erode(hull, self.templates.hull_core_kernel, borderType=cv2.BORDER_CONSTANT,
                             borderValue=0) if name == "dark hull" else None
            hull = cv2.morphologyEx(hull, cv2.MORPH_CLOSE, self.kernel, iterations=2)
            hull = cv2.bitwise_and(hull, self.mask)
            count, labels, stats, _ = cv2.connectedComponentsWithStats(hull)
            for index in range(1, count):
                left, top, w, h, area = map(int, stats[index])
                if area < 720 or min(w, h) < 17 or area < .25 * w * h:
                    continue
                component = labels[top:top+h, left:left+w] == index
                if core is not None and np.count_nonzero(core[top:top+h, left:left+w][component]) < 48:
                    continue
                distances = self.visibility.progress[top:top+h, left:left+w][component]
                rear, front = np.percentile(distances, [5, 95])
                if front - rear < 28:
                    continue
                px, py = (float(np.interp(front, self.offsets, axis)) for axis in self.path.T)
                confirmed = False
                if name == "dark hull":
                    # The exemplar faces down. Rotate the local search image
                    # to that heading using the tangent behind the hull front.
                    bx, by = (np.interp(front - 25, self.offsets, axis) for axis in self.path.T)
                    angle = np.degrees(np.arctan2(py - by, px - bx)) - 90
                    for turn in (0, 25, -25):
                        transform = cv2.getRotationMatrix2D((px, py), angle + turn, 1)
                        transform[:, 2] += np.array([65 - px, 85 - py])
                        search = cv2.warpAffine(canvas, transform, (130, 118))
                        score = cv2.matchTemplate(search, self.templates.ddt_template, cv2.TM_CCOEFF_NORMED)
                        if cv2.minMaxLoc(score)[1] >= .75:
                            confirmed = True
                            break
                    if not confirmed:
                        continue
                candidates.append(Candidate(px, py, float(front),
                                            (self.x + left, self.y + top, w, h), name, 0, True, confirmed))
        return candidates

    def bloon_color(self, patch):
        height, width = patch.shape[:2]
        core = patch[height // 4:height - height // 4, width // 4:width - width // 4]
        hsv = cv2.cvtColor(core, cv2.COLOR_BGR2HSV)
        hue, saturation, value = cv2.split(hsv)
        colored = (saturation >= 105) & (value >= 85)
        for name, bands in self.near_exit["hue_ranges"].items():
            hue_match = np.zeros(hue.shape, dtype=bool)
            for low, high in bands:
                hue_match |= (hue >= low) & (hue <= high)
            if np.mean(hue_match & colored) >= .55:
                return name
        return None

    def exit_hulls(self, canvas):
        # Search the final bends directly, even if overlapping hulls or effects
        # destroyed the connected component that ordinarily seeds tracking.
        radius = self.config["corridor_radius_px"]
        top, left = (s.start for s in self.exit_roi)
        small = cv2.resize(canvas[self.exit_roi], None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
        changed = (cv2.absdiff(small, self.exit_background).max(axis=2) >= 24).astype(np.float32)
        if not changed.any():
            return []
        # Reject matches on the calibrated road before selecting the best hull.
        eligible = {}
        best = {}
        for name, template in self.templates.exit_templates:
            th, tw = template.shape[:2]
            if th > small.shape[0] or tw > small.shape[1]:
                continue
            if (th, tw) not in eligible:
                coverage = cv2.blur(changed, (tw, th), anchor=(0, 0))
                eligible[th, tw] = coverage[:small.shape[0]-th+1, :small.shape[1]-tw+1] >= .15
            mask = eligible[th, tw]
            if not mask.any():
                continue
            scores = cv2.matchTemplate(small, template, cv2.TM_CCOEFF_NORMED)
            scores[~mask] = -1
            _, score, _, (u, v) = cv2.minMaxLoc(scores)
            if score < max(.82, best.get(name, (0,))[0]):
                continue
            if cv2.absdiff(small[v:v+th,u:u+tw], template).mean() > 18:
                continue
            px, py = left + 2*u + tw, top + 2*v + th
            progress, distance = self.project(px, py)
            if distance <= radius and self.offsets[-1]-progress <= self.config["urgent_distance_px"]:
                box = (px-tw, py-th, tw*2, th*2)
                best[name] = score, Candidate(px, py, progress, box, name, distance, True, True)
        return [point for _, point in best.values()]

    def route_hulls(self, canvas):
        bx, by, bw, bh = self.bad_region
        small = cv2.resize(canvas[by:by+bh, bx:bx+bw], None, fx=1/3, fy=1/3, interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        road = self.bad_mask[1::3, 1::3]
        result = []
        for name, low, high in (("BFB", (0, 170, 55), (5, 255, 235)),
                                ("ZOMG", (32, 160, 70), (50, 255, 255)),
                                ("MOAB", (95, 155, 90), (115, 255, 255))):
            paint = cv2.inRange(hsv, low, high)
            density = cv2.blur(paint, (9, 9))
            centers = (density >= 36) & (road != 0)
            if not centers.any():
                continue
            left, top, width, height = cv2.boundingRect(centers.astype(np.uint8))
            x, y = max(0, left-10), max(0, top-10)
            search = small[y:top+height+10, x:left+width+10]
            best = None
            for template in self.templates.route_templates[name]:
                h, w = template.shape[:2]
                if h > search.shape[0] or w > search.shape[1]:
                    continue
                scores = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
                sy, sx = y+h//2, x+w//2
                hits = (scores >= .83) & centers[sy:sy+scores.shape[0], sx:sx+scores.shape[1]]
                for v, u in zip(*np.nonzero(hits)):
                    col, row = 3*(sx+u)+1, 3*(sy+v)+1
                    progress = float(self.bad_progress[row,col])
                    if best and best.progress >= progress:
                        continue
                    if cv2.absdiff(search[v:v+h,u:u+w], template).mean() > 18:
                        continue
                    px, py = int(bx+col), int(by+row)
                    best = Candidate(px, py, progress, (px-3*w//2, py-3*h//2, 3*w, 3*h),
                                     name, 0, True, True)
            # Different exposed portions of a packed train need not show the
            # same fin. Look for both paint tones and nearby livery together.
            palettes = {
                "BFB": ((0,230,176), (2,255,202), (0,230,115), (2,255,157)),
                "ZOMG": ((36,235,233), (40,255,255), (37,230,196), (43,255,228)),
                "MOAB": ((96,180,228), (105,245,255), (105,170,120), (113,230,166)),
            }
            light_lo, light_hi, dark_lo, dark_hi = palettes[name]
            light = cv2.inRange(hsv, light_lo, light_hi)
            dark = cv2.inRange(hsv, dark_lo, dark_hi)
            trim = (cv2.inRange(hsv, (0,0,42), (179,40,102)) if name == "ZOMG"
                    else cv2.inRange(hsv, (0,0,220), (179,40,255)))
            marks = (centers & (light != 0) & (cv2.blur(light, (13,13)) > 40)
                     & (cv2.blur(dark, (13,13)) > 13) & (cv2.blur(trim, (13,13)) > 8))
            if marks.any():
                progress_map = self.bad_progress[1::3,1::3]
                v, u = np.unravel_index(np.argmax(np.where(marks, progress_map, -np.inf)), marks.shape)
                front = float(progress_map[v,u])
                if best is None or front > best.progress:
                    px, py = int(bx+3*u+1), int(by+3*v+1)
                    best = Candidate(px, py, front, (px-18, py-18, 37, 37), name, 0, True,
                                     best is not None and front - best.progress <= 65)
            if best:
                result.append(best)
        return result

    def associate(self, candidates, now):
        last = self.previous_observation
        hold = self.near_exit["hold_s"] if self.near_exit else 0
        links = []
        for i, track in enumerate(self.tracks):
            stamp, previous = track.points[-1]
            dt = now - stamp
            speed = track.trusted[1] if track.trusted and now - track.trusted[0] <= hold else None
            estimate = track.estimate()
            speed = estimate[0] if estimate else speed
            predicted = previous.progress + (speed * dt if speed else 0)
            missing = stamp != last
            if missing and (not track.trusted or now - track.trusted[0] > hold):
                continue
            for j, current in enumerate(candidates):
                if previous.large != current.large or (current.large and previous.appearance != current.appearance):
                    continue
                delta = current.progress - previous.progress
                distance = hypot(current.x - previous.x, current.y - previous.y)
                if missing and (not current.appearance or delta < -6
                                or abs(current.progress - predicted) > 22 + (speed or 0) * dt * .55):
                    continue
                if -18 <= delta <= MAX_SPEED * dt + 12 and distance <= MAX_SPEED * dt + 12:
                    links.append((abs(current.progress - predicted) + .35 * distance + 8 * missing, i, j))
        tracks, used_tracks, used_candidates = [], set(), set()
        for _, i, j in sorted(links):
            if i in used_tracks or j in used_candidates:
                continue
            track = self.tracks[i]
            stamp, previous = track.points[-1]
            current = candidates[j]
            changed = (previous.appearance and current.appearance
                       and previous.appearance != current.appearance)
            track.recovered = bool(changed or stamp != last)
            if track.recovered:
                track.points.clear()
            track.points.append((now, current))
            tracks.append(track)
            used_tracks.add(i)
            used_candidates.add(j)
        for i, track in enumerate(self.tracks):
            if i not in used_tracks and track.trusted and now - track.trusted[0] <= hold:
                tracks.append(track)
        for j, candidate in enumerate(candidates):
            if j not in used_candidates:
                track = Track(self.next_id)
                self.next_id += 1
                track.points.append((now, candidate))
                tracks.append(track)
        self.tracks = tracks
        self.previous_observation = now

    def near_exit_reason(self, track, remaining, now):
        point = track.points[-1][1]
        if (point.appearance in ("lead", "camo green") and self.near_exit
                and remaining <= self.config["urgent_distance_px"]
                and point.path_distance <= self.near_exit["centerline_px"]):
            return point.appearance + " bloon in final section"
        if point.appearance in ("ceramic", "fortified regrow ceramic") and remaining <= self.config["urgent_distance_px"]:
            return point.appearance + " in final section"
        if point.large:
            if point.hull_match and remaining <= self.config["urgent_distance_px"]:
                kind = "DDT" if point.appearance == "dark hull" else point.appearance
                return kind + " hull in final section"
            if remaining <= self.config["urgent_distance_px"] and track.estimate():
                return "large hull advancing in final section"
            return None
        if (not self.near_exit or not point.appearance or remaining > self.config["urgent_distance_px"]
                or point.path_distance > self.near_exit["centerline_px"]):
            return None
        if track.recovered and track.trusted and now - track.trusted[0] <= self.near_exit["hold_s"]:
            return "balloon reacquired in final section"
        if len(track.points) >= 2:
            _, previous = track.points[-2]
            advance = point.progress - previous.progress
            movement = hypot(point.x - previous.x, point.y - previous.y)
            if (previous.appearance == point.appearance and previous.path_distance <= self.near_exit["centerline_px"]
                    and advance >= max(self.near_exit["min_advance_px"], .7 * movement)):
                return "forward balloon in final section"
        return None

    def observe(self, canvas, rendered_ns, alignment, round_no):
        details = {}
        allow_bad_only = round_no is not None and round_no >= 100
        if not allow_bad_only:
            self.bad_only = False
            self.visibility_history.clear()
        if self.bad_only:
            changed = cv2.absdiff(canvas[self.y:self.y+self.h, self.x:self.x+self.w],
                                  self.baseline).max(axis=2) >= 42
            sections = self.visibility.measure(changed)
            candidates = []
            if round_no in DENSE_ROUNDS:
                visible = cv2.bitwise_and(changed.astype(np.uint8) * 255, self.mask)
                candidates = self.ceramic_candidates(canvas, visible)
        else:
            candidates, sections = self.detect(canvas)
        details["path_sections"] = sections
        final_obscured = any(row["final"] and row["obscured"] for row in sections)
        now = rendered_ns / SECOND
        # Count only aligned gameplay frames. A menu, minimized window, or
        # stale capture gives no reliable coordinates for an exit alert.
        self.visibility_history.append((now, final_obscured))
        while now - self.visibility_history[0][0] > 1:
            self.visibility_history.popleft()
        if allow_bad_only and now - self.visibility_history[0][0] >= .65:
            fraction = sum(flag for _, flag in self.visibility_history) / len(self.visibility_history)
            mode = fraction >= (.20 if self.bad_only else .80)
            if mode != self.bad_only:
                self.bad_only = mode
                self.tracks = [track for track in self.tracks
                               if track.points[-1][1].appearance == "BAD hull fragment"]
                self.hull_evidence.clear()
                if not mode:
                    candidates, sections = self.detect(canvas)
        if self.bad_only:
            details["mode"] = "bad_only"
        bad = self.bad_fragments(canvas)
        if bad:
            candidates = [p for p in candidates if p.appearance != "purple hull" or not any(
                abs(p.progress - fragment.progress) < self.config["corridor_radius_px"] for fragment in bad)]
        candidates.extend(bad)
        candidates.extend(self.exit_hulls(canvas))
        candidates.extend(self.route_hulls(canvas))
        self.associate(candidates, now)
        status, rows = "observing", []
        near_reason = None
        for track in self.tracks:
            if track.points[-1][0] != now:
                continue
            point = track.points[-1][1]
            remaining = max(0.0, float(self.offsets[-1]) - point.progress)
            estimate = track.estimate()
            row = asdict(point)
            row.update(id=track.id, remaining_px=round(remaining, 1), risk=None,
                       eta_s=None, confidence=None, points=[(p.x, p.y) for _, p in track.points])
            # Forward motion alone also describes projectiles fired down the road.
            if estimate and point.appearance is not None:
                speed, confidence = estimate
                eta = remaining / speed
                if point.appearance == "BAD hull fragment":
                    details.setdefault("confirmed_bad_fronts", []).append((point.progress, speed))
                track.trusted = (now, speed)
                row.update(eta_s=round(eta, 3), confidence=round(confidence, 3),
                           speed_px_s=round(speed, 1))
                if eta <= self.config["urgent_eta_s"] and remaining <= self.config["urgent_distance_px"]:
                    row["risk"] = "urgent"
                    status = "urgent"
                elif eta <= self.config["warn_eta_s"]:
                    row["risk"] = "warning"
                    if status != "urgent":
                        status = "warning"
            if (point.appearance in ("BFB", "ZOMG", "MOAB") and point.hull_match
                    and remaining <= 2*self.config["urgent_distance_px"] and status == "observing"):
                row["risk"] = status = "warning"
            reason = self.near_exit_reason(track, remaining, now)
            if (not reason and point.appearance == "BAD hull fragment" and self.bad_approach
                    and remaining <= self.config["urgent_distance_px"]):
                stamp, offset, fronts = self.bad_approach
                dt = now - stamp
                if (offset == alignment and 0 < dt <= MAX_GAP_S and any(
                        3 <= point.progress - front <= MAX_SPEED * dt + 12
                        and abs(point.progress - front - speed * dt) <= 22 + speed * dt * .55
                        for front, speed in fronts)):
                    reason = "approaching BAD reacquired in final section"
            if reason:
                row.update(risk="urgent", trigger=reason)
                status, near_reason = "urgent", reason
                if not estimate and len(track.points) >= 2:
                    last_time, last_point = track.points[-2]
                    speed = (point.progress - last_point.progress) / (now - last_time)
                    if 25 <= speed <= MAX_SPEED:
                        track.trusted = (now, speed)
            rows.append(row)
        if "confirmed_bad_fronts" in details:
            self.bad_approach = (now, alignment, details["confirmed_bad_fronts"])
        elif self.bad_approach and now - self.bad_approach[0] > MAX_GAP_S:
            self.bad_approach = None
        if bad or self.bad_approach:
            details["bad_visibility"] = "visible" if bad else "temporarily_missing"
        reason = {"observing": "no confirmed threat", "warning": "confirmed forward approach",
                  "urgent": "short ETA in final section"}[status]
        if near_reason:
            reason = near_reason
        visible_hull_warning = any(row["risk"] == "warning" and row["hull_match"]
                                   for row in rows)
        if visible_hull_warning and status == "warning":
            reason = "identified hull near final section"
        if final_obscured and status != "urgent" and not self.bad_only and not visible_hull_warning:
            status, reason = "unknown", "final path is obscured"
        recent_hull = self.obscured_hull(now, rows, sections)
        if status == "unknown" and recent_hull is not None:
            status, reason = "urgent", "final path obscured after approaching hull"
            details["prior_hull_id"] = recent_hull
        if status == "observing" and any(row["obscured"] for row in sections):
            reason = "upstream path partly obscured"
        if self.bad_only and status not in ("urgent", "warning"):
            status, reason = "unknown", "BAD only: no confirmed approach"
        elif self.bad_only and not visible_hull_warning:
            reason = near_reason or "BAD only: approaching hull fragments"
        else:
            self.visibility_history[-1] = (now, status == "unknown" and final_obscured)
        urgent_distance = self.config["urgent_distance_px"]
        for row in rows:
            if row["appearance"] in ROUND_TARGETS.get(round_no, ()) and row["remaining_px"] <= 2.5*urgent_distance:
                risk = "urgent" if row["remaining_px"] <= 1.5*urgent_distance else "warning"
                if status != "urgent":
                    status, reason = risk, "key round: expected bloon approaching exit"
                    row.update(risk=risk, trigger=reason)
        queue = self.advancing_queue(canvas, now, round_no, candidates)
        if queue is not None:
            remaining = float(self.offsets[-1] - queue)
            details["queue_remaining_px"] = round(remaining, 1)
            priority = round_no in DENSE_ROUNDS
            if status != "urgent" and remaining <= urgent_distance * (2.6 if priority else 1.8):
                status = "urgent" if remaining <= urgent_distance * (1.65 if priority else 1) else "warning"
                reason = "key round: advancing bloon queue" if priority else "advancing bloon queue"
        return {"status": status, "reason": reason, "tracks": rows,
                **details}

    def advancing_queue(self, canvas, now, round_no, candidates):
        pixels = canvas[self.queue_y,self.queue_x]
        changed = cv2.absdiff(pixels, self.queue_background).max(axis=2) >= 45
        occupied = (changed.mean(axis=1) >= .55).astype(np.uint8)[None,:]
        occupied = cv2.morphologyEx(occupied, cv2.MORPH_CLOSE, np.ones((1,3), np.uint8))[0]
        edges = np.diff(np.r_[0, occupied, 0].astype(int))
        runs = [(float(self.queue_steps[a]), float(self.queue_steps[b-1]))
                for a,b in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)) if b-a >= 6]
        previous = self.queue_history
        # At fast speed a long pack can move beyond its entire previous footprint.
        # Compare both ends and the color inside the pack before linking across a gap.
        colors = {}
        if round_no in DENSE_ROUNDS:
            for start, front in runs:
                if front-start >= 56:
                    band = pixels[(self.queue_steps >= start) & (self.queue_steps <= front)]
                    colors[start, front] = np.median(band.reshape(-1,3), axis=0)
        speeds = {}
        self.queue_history = now, round_no, runs, colors, speeds
        if not previous or previous[1] != round_no or not 0 < now-previous[0] <= MAX_GAP_S:
            return None
        max_advance = MAX_SPEED*(now-previous[0])+16
        for start, front in reversed(runs):
            # At fast speed a compact pack can clear its old position completely.
            # Link three sightings along the calibrated path even when effects change its color.
            if round_no in DENSE_ROUNDS:
                dt = now - previous[0]
                for old_start, old_front in previous[2]:
                    advance = front - old_front
                    if (start <= old_front + 16 or not 0 < advance <= max_advance
                            or not 0 < start-old_start <= max_advance
                            or abs((front-start)-(old_front-old_start)) > 16):
                        continue
                    speed = advance / dt
                    speeds.setdefault((start, front), []).append(speed)
                    if any(abs(advance - old_speed*dt) <= 16 + advance*.20
                           for old_speed in previous[4].get((old_start, old_front), ())):
                        return front
            color = colors.get((start, front))
            if color is not None and any(
                    start > old_front+16 and 0 < front-old_front <= max_advance
                    and 0 < start-old_start <= max_advance
                    and abs((front-start)-(old_front-old_start)) <= 16
                    and np.max(np.abs(color-old_color)) <= 25
                    for (old_start,old_front), old_color in previous[3].items()):
                return front
            if not any(start <= old_front + 16 and old_start <= start+24
                       and 8 <= front-old_front <= MAX_SPEED*(now-previous[0])+16
                       for old_start,old_front in previous[2]):
                continue
            translating = any(8 <= start-old_start <= MAX_SPEED*(now-previous[0])+16
                              and 8 <= front-old_front <= MAX_SPEED*(now-previous[0])+16
                              and start <= old_front+16 for old_start,old_front in previous[2])
            if (round_no in DENSE_ROUNDS and translating) or sum(
                    not p.large and bool(p.appearance) and start-8 <= p.progress <= front+8
                    for p in candidates) >= 2 or self.queue_has_markers(canvas, start, front):
                return front
        return None

    def queue_has_markers(self, canvas, start, front):
        # Compare exposed sprite interiors without requiring separate outlines.
        xs = self.queue_x[(self.queue_steps >= start) & (self.queue_steps <= front)]
        ys = self.queue_y[(self.queue_steps >= start) & (self.queue_steps <= front)]
        left, top = max(0,int(xs.min())-12), max(0,int(ys.min())-12)
        patch = canvas[top:int(ys.max())+13, left:int(xs.max())+13]
        small = cv2.resize(patch, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
        seen = []
        for marker in queue_markers():
            scores = cv2.matchTemplate(small, marker, cv2.TM_CCOEFF_NORMED)
            for v,u in zip(*np.nonzero(scores >= .87)):
                if cv2.absdiff(small[v:v+9,u:u+9], marker).mean() > 18:
                    continue
                progress, distance = self.project(left+2*u+9, top+2*v+9)
                if distance <= self.config["corridor_radius_px"] and start-8 <= progress <= front+8:
                    if any(abs(progress-other) >= 18 for other in seen):
                        return True
                    seen.append(progress)
        return False

    def bad_fragments(self, canvas):
        bx, by, bw, bh = self.bad_region
        patch = canvas[by:by+bh, bx:bx+bw]
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        # Two adjacent paint tones measured on the purple BAD. Keep distinct
        # fragments independent so an explosion cannot bridge distant hulls.
        paint = cv2.inRange(hsv, (146, 220, 145), (153, 255, 190))
        stripe = cv2.inRange(hsv, (146, 220, 62), (153, 255, 134))
        visible = cv2.bitwise_and(paint | stripe, self.bad_mask)
        count, labels, stats, _ = cv2.connectedComponentsWithStats(visible)
        result = []
        for idx in range(1, count):
            x, y, w, h, area = map(int, stats[idx])
            if area < 160 or min(w, h) < 9:
                continue
            roi = np.s_[y:y+h, x:x+w]
            part = labels[roi] == idx
            if np.count_nonzero(paint[roi][part]) < 80 or np.count_nonzero(stripe[roi][part]) < 20:
                continue
            front = float(np.percentile(self.bad_progress[roi][part], 95))
            px, py = (float(np.interp(front, self.bad_offsets, axis)) for axis in self.bad_path.T)
            result.append(Candidate(px, py, front, (bx+x, by+y, w, h),
                                    "BAD hull fragment", 0, True))
        return result

    def obscured_hull(self, now, tracks, sections):
        # Only direct observations renew this short window. Occlusion itself
        # cannot keep an alert alive once its supporting evidence expires.
        self.hull_evidence = [item for item in self.hull_evidence if now - item[0] <= MAX_GAP_S]
        for track in tracks:
            if track["large"] and track["risk"] and track["remaining_px"] <= (
                    self.config["urgent_distance_px"] + self.config["corridor_radius_px"] * 2):
                self.hull_evidence.append((now, track["progress"], track["id"]))
        for stamp, front, track_id in reversed(self.hull_evidence):
            reach = front + MAX_SPEED * (now - stamp)
            if any(s["final"] and s["obscured"] and s["start_px"] <= reach
                   and s["end_px"] >= front - self.config["corridor_radius_px"] for s in sections):
                return track_id
        return None

