"""Visual evidence of alignment and coverage, independent of balloon tracking."""

from dataclasses import dataclass
from math import ceil, hypot
from statistics import median

import cv2
import numpy as np


@dataclass(frozen=True)
class Alignment:
    offset: tuple[int, int] | None
    scores: list[float]
    inliers: tuple[int, ...] = ()
    reason: str | None = None


class Landmarks:
    def __init__(self, background, anchors, options):
        self.background = background
        self.gray = cv2.cvtColor(background, cv2.COLOR_BGR2GRAY)
        self.anchors = anchors
        self.guards = set(options.get("scene_anchors", []))
        self.min_inliers = options.get("min_map_anchors", len(anchors) - len(self.guards))
        self.min_span = options.get("min_map_span_px", 0)
        self.radius = options.get("search_radius_px", 8)
        self.tolerance = options.get("agreement_px", 2)
        if self.radius < 0 or self.tolerance < 0 or self.min_span < 0:
            raise ValueError("Landmark search and agreement distances must be nonnegative.")
        if not (2 <= self.min_inliers <= len(anchors) - len(self.guards)):
            raise ValueError("At least two map landmarks are required for alignment.")
        if any(i < 0 or i >= len(anchors) for i in self.guards):
            raise ValueError("Scene landmark index is outside the anchor list.")
        height, width = self.gray.shape
        if any(w < 2 or h < 2 or not (0 <= x <= width - w and 0 <= y <= height - h)
               for x, y, w, h in anchors):
            raise ValueError("Landmark rectangles must fit the reference image.")

    def match(self, canvas):
        gray = cv2.cvtColor(canvas, cv2.COLOR_BGR2GRAY)
        votes, scores = {}, []
        for i, (x, y, w, h) in enumerate(self.anchors):
            left, top = max(0, x - self.radius), max(0, y - self.radius)
            search = gray[top:y + h + self.radius, left:x + w + self.radius]
            patch = self.gray[y:y + h, x:x + w]
            scoremap = cv2.matchTemplate(search, patch, cv2.TM_CCOEFF_NORMED)
            _, score, _, (u, v) = cv2.minMaxLoc(scoremap)
            u, v = u + left, v + top
            error = cv2.absdiff(canvas[v:v + h, u:u + w], self.background[y:y + h, x:x + w]).mean()
            scores.append(round(float(score), 3))
            if score >= .84 and error < 18:
                votes[i] = (u - x, v - y)
        if not self.guards.issubset(votes):
            return Alignment(None, scores, reason="gameplay UI anchor is obscured or missing")
        map_votes = {i: v for i, v in votes.items() if i not in self.guards}
        # Test consensus around each vote. A single large object can hide multiple labels,
        # so the supporting landmarks also need to span a useful part of the map.
        groups = set()
        for dx, dy in map_votes.values():
            group = tuple(i for i, (u, v) in map_votes.items()
                          if abs(dx - u) <= self.tolerance and abs(dy - v) <= self.tolerance)
            if len(group) >= self.min_inliers and self.span(group) >= self.min_span:
                groups.add(group)
        if not groups:
            return Alignment(None, scores, reason="insufficient agreeing map landmarks")
        greatest = max(map(len, groups))
        best = sorted(group for group in groups if len(group) == greatest)
        offsets = [tuple(round(median(axis)) for axis in zip(*(map_votes[i] for i in group)))
                   for group in best]
        offset = offsets[0]
        if any(max(abs(x - offset[0]), abs(y - offset[1])) > self.tolerance for x, y in offsets):
            return Alignment(None, scores, reason="map landmarks disagree on alignment")
        return Alignment(offset, scores, best[0])

    def span(self, group):
        a = self.anchors
        return max(hypot((a[i][0] + a[i][2] / 2) - (a[j][0] + a[j][2] / 2),
                         (a[i][1] + a[i][3] / 2) - (a[j][1] + a[j][3] / 2))
                   for n, i in enumerate(group) for j in group[n + 1:])


class CorridorVisibility:
    def __init__(self, mask, origin, path, offsets, final_start, options):
        self.limit = options.get("max_changed_fraction", .43)
        length = options.get("section_length_px", 76)
        if not 0 < self.limit <= 1 or length <= 0:
            raise ValueError("Invalid corridor coverage thresholds.")
        sections = []
        for start, end, final in ((0, final_start, False), (final_start, float(offsets[-1]), True)):
            if end > start:
                boundaries = np.linspace(start, end, ceil((end - start) / length) + 1)
                sections.extend((float(a), float(b), final) for a, b in zip(boundaries, boundaries[1:]))
        self.sections = sections
        self.ends = np.array([b for _, b, _ in sections])
        self.inside = mask != 0
        rows, cols = np.nonzero(self.inside)
        points = np.column_stack((cols + origin[0], rows + origin[1])).astype(np.float32)
        best = np.full(len(points), np.inf)
        progress = np.zeros(len(points))
        for i, vector in enumerate(np.diff(path, axis=0)):
            delta = points - path[i]
            fraction = np.clip(np.sum(delta * vector, axis=1) / np.sum(vector**2), 0, 1)
            distance = np.sum((delta - fraction[:, None] * vector)**2, axis=1)
            nearer = distance < best
            best[nearer] = distance[nearer]
            progress[nearer] = offsets[i] + fraction[nearer] * (offsets[i + 1] - offsets[i])
        self.indices = self.indices_for(progress)
        self.progress = np.zeros(mask.shape, dtype=np.float32)
        self.progress[self.inside] = progress
        self.area = np.bincount(self.indices, minlength=len(sections))

    def indices_for(self, progress):
        return np.minimum(np.searchsorted(self.ends, progress, side="right"), len(self.ends) - 1)

    def measure(self, changed):
        counts = np.bincount(self.indices[changed[self.inside] != 0], minlength=len(self.sections))
        rows = []
        for i, (start, end, final) in enumerate(self.sections):
            ratio = float(counts[i] / self.area[i]) if self.area[i] else 1.0
            rows.append({"start_px": round(start, 1), "end_px": round(end, 1), "final": final,
                         "changed_fraction": round(ratio, 3), "obscured": ratio >= self.limit})
        return rows
