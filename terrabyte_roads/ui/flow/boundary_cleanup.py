"""Find connections between line ends at shared tile edges in run pixel coordinates."""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ...cloud.runref import RunRef

Point = Tuple[float, float]
Path = Tuple[Point, ...]
Tile = Tuple[int, int]
Edge = Tuple[int, int, int]

TANGENT_PX = 8.0
HEADING_CHECK_PX = 3.0
AUTO_GAP_PX = 12.0
AUTO_GAP_M = 4.0
MIN_COSINE = math.sqrt(0.5)
CLOSE_FRACTION = 0.5
CLOSE_MIN_COSINE = -0.5
JUNCTION_PX = 0.5
ROAD_CLASSES = frozenset({1, 2, 3})
EPS = 1e-7


@dataclass(frozen=True)
class BoundaryEdit:
    line_ids: Tuple[int, ...]
    points: Path
    preview: Tuple[Path, ...]
    tiles: Tuple[Tile, ...]
    joins: int
    class_id: int


@dataclass(frozen=True)
class _End:
    line: int
    side: int
    point: Point
    heading: Point
    edge: Edge
    edge_side: int
    local: Path
    direction_sample: Point


@dataclass(frozen=True)
class _Connection:
    ends: Tuple[_End, ...]
    vertex: Point
    cost: float
    merge: bool = True


def auto_gap_m(ref: RunRef) -> float:
    return min(AUTO_GAP_PX * ref.gsd_m, AUTO_GAP_M)


def _sample_from_tip(points: Path, distance: float) -> Point:
    """Sample the line's approach direction near an endpoint."""
    for start, stop in zip(points, points[1:]):
        length = math.dist(start, stop)
        if distance <= length:
            return tuple(a + (b - a) * distance / length for a, b in zip(start, stop))
        distance -= length
    return points[-1]


def _tile_edges(tile: Tile, point: Point, size: int, tiles: set,
                radius_px: Point) -> Iterable[Tuple[Edge, int]]:
    indices = (tile[1], tile[0])
    for axis in (0, 1):
        curr, along = indices[axis], indices[1 - axis]
        tangent = point[1 - axis]
        if not along * size - EPS <= tangent <= (along + 1) * size + EPS:
            continue
        for side, fixed in ((1, curr), (-1, curr + 1)):
            delta = side * (point[axis] - fixed * size)
            neighbor = (tile[0], curr - side) if axis == 0 else (curr - side, tile[1])
            if -EPS <= delta <= radius_px[axis] + EPS and neighbor in tiles:
                yield (axis, fixed, along), side


def _within_tile(point: Point, tile: Tile, size: int) -> bool:
    return all(index * size - EPS <= p <= (index + 1) * size + EPS for p, index in zip(point, tile[::-1]))


def _endpoints(index: int, points: Path, provenance: set, size: int, tiles: set,
               radius_px: Point) -> Iterable[_End]:
    active_tiles = provenance & tiles
    for side, tip in enumerate((points[0], points[-1])):
        options = [(edge, edge_side, tile) for tile in active_tiles
                   for edge, edge_side in _tile_edges(tile, tip, size, tiles, radius_px)]
        if not options:
            continue
        ordered = points if side == 0 else points[::-1]
        inside = _sample_from_tip(ordered, TANGENT_PX)
        dx, dy = tip[0] - inside[0], tip[1] - inside[1]
        norm = math.hypot(dx, dy)
        if norm <= EPS:
            continue
        local = ordered[:2]
        if local[0] == local[1]:
            continue
        sample = _sample_from_tip(ordered, HEADING_CHECK_PX)
        for edge, edge_side, tile in options:
            if (edge_side * (dx, dy)[edge[0]] < -EPS
                    and all(_within_tile(point, tile, size) for point in local)):
                yield _End(index, side, tip, (dx / norm, dy / norm), edge, edge_side, local, sample)


def _candidate_pairs(group: Sequence[_End], scale: Point, gap_m: float,
                     limit_px: float, radius_px: Point, close_turns: bool = True) -> Iterable[Tuple[_End, _End]]:
    axis = group[0].edge[0]
    along = 1 - axis
    high = sorted((end for end in group if end.edge_side > 0), key=lambda end: end.point[along])
    offsets = [end.point[along] for end in high]
    radius = radius_px[along]
    for left in (end for end in group if end.edge_side < 0):
        t = left.point[along]
        start = bisect_left(offsets, t - radius - EPS)
        stop = bisect_right(offsets, t + radius + EPS)
        for right in high[start:stop]:
            if left.line == right.line:
                continue
            delta = tuple(b - a for a, b in zip(left.point, right.point))
            tangent_agreement = -sum(a * b for a, b in zip(left.heading, right.heading))
            ground, px = math.hypot(*(d * s for d, s in zip(delta, scale))), math.hypot(*delta)
            if ground > gap_m + EPS or px > limit_px + EPS:
                continue
            close = (close_turns and ground <= CLOSE_FRACTION * gap_m + EPS
                     and px <= CLOSE_FRACTION * limit_px + EPS)
            if (close and tangent_agreement >= CLOSE_MIN_COSINE - EPS
                    or tangent_agreement >= MIN_COSINE - EPS and _follows_headings(left, right)):
                yield left, right


def _follows_headings(left: _End, right: _End) -> bool:
    dx, dy = (b - a for a, b in zip(left.direction_sample, right.direction_sample))
    min_projection = math.hypot(dx, dy) * MIN_COSINE - EPS
    return (dx * left.heading[0] + dy * left.heading[1] >= min_projection
            and -(dx * right.heading[0] + dy * right.heading[1]) >= min_projection)


def _boundary_vertex(left: _End, right: _End, size: int) -> Optional[Point]:
    axis, fixed, _ = left.edge
    seam = fixed * size
    if not left.local[-1][axis] < seam < right.local[-1][axis]:
        return None
    along = (left.point[1 - axis] + right.point[1 - axis]) / 2
    return (seam, along) if axis == 0 else (along, seam)


def _ground(a: Point, b: Point, scale: Point) -> float:
    return math.hypot(*((p - q) * s for p, q, s in zip(a, b, scale)))


def _length(path: Path, scale: Point) -> float:
    return sum(_ground(a, b, scale) for a, b in zip(path, path[1:]))


def _point_segment_distance(point: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length_sq = dx * dx + dy * dy
    if not length_sq:
        return math.dist(point, a)
    px, py = point[0] - a[0], point[1] - a[1]
    t = max(0.0, min(1.0, (px * dx + py * dy) / length_sq))
    return math.hypot(px - t * dx, py - t * dy)


def _cross(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _intersects(a: Point, b: Point, c: Point, d: Point, anchor: Optional[Point] = None) -> bool:
    if anchor in (a, b) and anchor in (c, d):
        if a == anchor:
            a, b = b, a
        if c == anchor:
            c, d = d, c
        return (_point_segment_distance(a, c, d) <= EPS or _point_segment_distance(c, a, b) <= EPS)
    x, y = _cross(a, b, c), _cross(a, b, d)
    z, w = _cross(c, d, a), _cross(c, d, b)
    if ((x < 0 < y) or (y < 0 < x)) and ((z < 0 < w) or (w < 0 < z)):
        return True
    return any(_point_segment_distance(p, start, stop) <= EPS
               for p, start, stop in ((a, c, d), (b, c, d), (c, a, b), (d, a, b)))


class _SegmentIndex:
    """Index segments for spatial lookup."""

    def __init__(self, paths: Sequence[Path], cell_size: float):
        self.cell_size = cell_size
        self.cells = defaultdict(list)
        self.long = []
        for line, points in enumerate(paths):
            for index, (a, b) in enumerate(zip(points, points[1:])):
                if a == b:
                    continue
                for bucket in self._buckets(a, b):
                    bucket.append((line, index, a, b))

    def _buckets(self, a: Point, b: Point):
        xs, ys = self._ranges(a, b)
        if len(xs) * len(ys) > 64:
            yield self.long
        else:
            for x in xs:
                for y in ys:
                    yield self.cells[x, y]

    def _ranges(self, a: Point, b: Point, pad: float = 0):
        return tuple(range(math.floor((min(x, y) - pad) / self.cell_size),
                           math.floor((max(x, y) + pad) / self.cell_size) + 1) for x, y in zip(a, b))

    def near(self, a: Point, b: Point, pad: float = EPS):
        xs, ys = self._ranges(a, b, pad)
        found = set(self.long)
        for x in xs:
            for y in ys:
                found.update(self.cells.get((x, y), ()))
        return found


def _proper_crossing(a: Point, b: Point, c: Point, d: Point) -> int:
    """Return the orientation of an interior crossing, or zero for other segment pairs."""
    c_side, d_side = _cross(a, b, c), _cross(a, b, d)
    a_side, b_side = _cross(c, d, a), _cross(c, d, b)
    if c_side * d_side < 0 and a_side * b_side < 0 and min(map(abs, (a_side, b_side, c_side, d_side))) > EPS:
        return 1 if c_side > 0 else -1
    return 0


def _contact(a: Point, b: Point, c: Point, d: Point, anchor: Optional[Point] = None) -> int:
    """Classify the contact between two segments, including the orientation of interior crossings."""
    crossing = _proper_crossing(a, b, c, d)
    if crossing:
        return crossing
    return 2 if _intersects(a, b, c, d, anchor) else 0


def _matched_pairs(groups: Dict[Tuple[Edge, object], List[_End]], classes: Sequence[int], scale: Point,
                   gap_m: float, limit_px: float, radius_px: Point, size: int) -> List[_Connection]:
    """Yield pairs whose ends clearly prefer each other over alternative matches."""
    best = {}
    for ends in groups.values():
        for left, right in _candidate_pairs(ends, scale, gap_m, limit_px, radius_px):
            key = (left.line, left.side), (right.line, right.side)
            sharp = -sum(a * b for a, b in zip(left.heading, right.heading)) < MIN_COSINE - EPS
            rank = (classes[left.line] != classes[right.line]) + sharp, _ground(left.point, right.point, scale)
            if key not in best or rank < best[key][0]:
                best[key] = rank, left, right
    options = defaultdict(list)
    for key, (rank, _, _) in best.items():
        for end in key:
            options[end].append(rank)
    margin = max(scale)
    pairs = []
    for key, (rank, left, right) in best.items():
        tier, cost = rank
        ranked = [sorted(options[end]) for end in key]
        if any(r[0] < rank or any(t == tier and c <= 2 * cost + margin for t, c in r[1:]) for r in ranked):
            continue
        vertex = _boundary_vertex(left, right, size)
        if vertex is not None:
            pairs.append(_Connection((left, right), vertex, cost))
    return pairs


def _apply(conns: Sequence[_Connection], active: Iterable[int], paths: Sequence[Path]):
    """Move connected ends to their shared vertex and track the connections affecting each segment."""
    final = list(paths)
    tips = defaultdict(list)
    for pos in sorted(active):
        conn = conns[pos]
        for end in conn.ends:
            path = final[end.line]
            if end.side == 0:
                final[end.line] = (conn.vertex,) + path[1:]
                tips[end.line, 0].append(pos)
            else:
                final[end.line] = path[:-1] + (conn.vertex,)
                tips[end.line, len(path) - 2].append(pos)
    return final, tips


def _conflicts(conns: Sequence[_Connection], active: Iterable[int], paths: Sequence[Path],
               final: Sequence[Path], tips: dict, cell: float,
               contains: Optional[Callable[[Path], bool]]) -> Iterable[set]:
    """Yield connections that add, remove or change segment contacts when applied together."""
    index = _SegmentIndex(final, cell)
    for (line, seg), owners in tips.items():
        a, b = final[line][seg:seg + 2]
        if math.dist(a, b) <= EPS:
            yield set(owners)
            continue
        before = paths[line][seg:seg + 2]
        for other, other_seg, c, d in index.near(a, b) | index.near(*before):
            if (other, other_seg) == (line, seg):
                continue
            peers = tips.get((other, other_seg), ())
            joined = {conns[pos].vertex for pos in set(owners) & set(peers)}
            shared = set(joined)
            if other == line and abs(other_seg - seg) == 1:
                shared.add(final[line][max(seg, other_seg)])
            anchor = next(iter(shared)) if len(shared) == 1 else None
            if joined:
                expected = 0
            else:
                expected = _contact(*before, *paths[other][other_seg:other_seg + 2], anchor)
            if _contact(a, b, c, d, anchor) != expected:
                yield set(owners) | set(peers)
    if contains is None:
        return
    for pos in active:
        inside = False
        for end in conns[pos].ends:
            seg = 0 if end.side == 0 else len(final[end.line]) - 2
            leg = final[end.line][seg:seg + 2]
            far, original_far = (leg[1], paths[end.line][1]) if end.side == 0 else (leg[0], paths[end.line][-2])
            if (_in_area(contains, conns[pos].vertex, far, original_far)
                    and _in_area(contains, end.local[0], end.local[1], end.local[1])):
                inside = True
            elif any(math.dist(p, q) > EPS for p, q in zip(leg, paths[end.line][seg:seg + 2])):
                yield set(tips[end.line, seg])
        if not inside:
            yield {pos}


def _in_area(contains: Callable[[Path], bool], tip: Point, far: Point, original_far: Point) -> bool:
    """Check a moved line end against the review area while allowing an unchanged clipped endpoint."""
    if contains((tip, far)):
        return True
    if math.dist(far, original_far) > EPS or math.dist(tip, far) <= EPS:
        return False
    return contains((tip, tuple((a + b) / 2 for a, b in zip(tip, far))))


def _settle(conns: Sequence[_Connection], active: set, alternatives: dict, paths: Sequence[Path],
            cell: float, contains: Optional[Callable[[Path], bool]]):
    """Resolve conflicts between proposed connections and return the accepted edits."""
    while True:
        final, tips = _apply(conns, active, paths)
        dropped = set()
        for group in _conflicts(conns, active, paths, final, tips, cell, contains):
            if not group & dropped:
                dropped.add(max(group, key=lambda pos: (conns[pos].cost, pos)))
        if not dropped:
            return active, final
        active -= dropped
        for pos in dropped:
            active.update(alternatives.pop(pos, ()))


def _chain(start: int, paths: Sequence[Path], links: dict) -> Tuple[Path, Tuple[int, ...], Tuple[Path, ...]]:
    line = start
    entering_side = int((line, 0) in links and (line, 1) not in links)
    points, lines, preview = [], [], []
    while True:
        ordered = paths[line] if entering_side == 0 else paths[line][::-1]
        exit_conn = links.get((line, 1 - entering_side))
        begin = 1 if lines else 0
        stop = len(ordered) - 1 if exit_conn is not None else len(ordered)
        points.extend(ordered[begin:stop])
        lines.append(line)
        if exit_conn is None:
            return tuple(points), tuple(lines), tuple(preview)
        _, opposite, bridge = exit_conn
        points.append(bridge[1])
        preview.append(bridge)
        line, entering_side = opposite.line, opposite.side
        if line == start:
            return tuple(points), tuple(lines), tuple(preview)


def _crossroads(group, size, scale, gap_m, limit_px):
    """Find isolated pairs of crossing continuations at a shared tile edge."""
    axis, fixed, _ = group[0].edge
    along = 1 - axis
    radius = min(gap_m / scale[along], limit_px)
    ordered = sorted(group, key=lambda end: end.point[along])
    cuts = [0] + [i for i in range(1, len(ordered))
                  if ordered[i].point[along] - ordered[i - 1].point[along] > radius + EPS] + [len(ordered)]
    for lo, hi in zip(cuts, cuts[1:]):
        arms = ordered[lo:hi]
        if len(arms) != 4 or len({end.line for end in arms}) != 4:
            continue
        if any(math.dist(a.point, b.point) > limit_px + EPS or
               math.hypot(*((x - y) * m for x, y, m in zip(a.point, b.point, scale))) > gap_m + EPS
               for a, b in combinations(arms, 2)):
            continue
        pairs = list(_candidate_pairs(arms, scale, gap_m, limit_px, (radius, radius), close_turns=False))
        if len(pairs) != 2 or len({end.line for pair in pairs for end in pair}) != 4:
            continue
        (left, right), (other_left, other_right) = pairs
        if abs(sum(a * b for a, b in zip(left.heading, other_left.heading))) >= MIN_COSINE:
            continue
        if (left.point[along] - other_left.point[along]) * (right.point[along] - other_right.point[along]) > EPS:
            continue
        midpoint = sum(end.point[along] for end in arms) / 4
        vertex = (fixed * size, midpoint) if axis == 0 else (midpoint, fixed * size)
        if any(math.dist(end.point, vertex) > EPS for end in arms):
            yield arms, vertex


def plan_boundaries(lines: Sequence[dict], ref: RunRef, *, max_gap_m: Optional[float] = None,
                    contains: Optional[Callable[[Path], bool]] = None,
                    tile_cells: Optional[Iterable[Tile]] = None) -> List[BoundaryEdit]:
    """Plan boundary stitches and junctions from line geometry and source tiles."""
    scale = ref.metres_per_pixel_xy()
    if ref.tile_px <= 0 or min(scale) <= 0 or (max_gap_m is not None and not 0.01 <= max_gap_m <= 12):
        return []
    gap_m = auto_gap_m(ref) if max_gap_m is None else max_gap_m
    limit_px = AUTO_GAP_PX if max_gap_m is None else math.inf
    radius_px = tuple(min(gap_m / metres_per_px, limit_px) for metres_per_px in scale)
    rows, cols = ref.rows, ref.cols
    provenance = [{tuple(tile) for tile in line.get("tiles") or ()
                   if 0 <= tile[0] < rows and 0 <= tile[1] < cols} for line in lines]
    completed = set().union(*provenance) if tile_cells is None else {tuple(tile) for tile in tile_cells}
    paths = [_distinct(tuple((float(x), float(y)) for x, y in line["points"])) for line in lines]
    groups = defaultdict(list)
    for pos, (line, path, tiles) in enumerate(zip(lines, paths, provenance)):
        if len(path) >= 2 and line.get("eligible", True):
            for end in _endpoints(pos, path, tiles, ref.tile_px, completed, radius_px):
                class_id = int(line["class_id"])
                groups[end.edge, ROAD_CLASSES if class_id in ROAD_CLASSES else class_id].append(end)
    index = _SegmentIndex(paths, ref.tile_px / 8)
    if contains is not None:
        contains = _cached(contains)

    def loose(conn):
        members = {end.line for end in conn.ends}
        return not any(line not in members and _point_segment_distance(end.point, a, b) <= JUNCTION_PX
                       for end in conn.ends for line, _, a, b in index.near(end.point, end.point, JUNCTION_PX))

    conns = []
    node_of = {}
    by_class = defaultdict(list)
    for (_, family), ends in groups.items():
        if family is ROAD_CLASSES:
            for end in ends:
                by_class[end.edge, int(lines[end.line]["class_id"])].append(end)
    for ends in by_class.values():
        for arms, vertex in _crossroads(ends, ref.tile_px, scale, gap_m, limit_px):
            keys = [(e.line, e.side) for e in arms]
            cost = max(_ground(a.point, b.point, scale) for a, b in combinations(arms, 2))
            node = _Connection(tuple(arms), vertex, cost, merge=False)
            if (node_of.keys().isdisjoint(keys) and loose(node)
                    and all(math.dist(vertex, e.local[-1]) > EPS for e in arms)):
                node_of.update((key, len(conns)) for key in keys)
                conns.append(node)
    active = set(range(len(conns)))
    alternatives = defaultdict(list)
    classes = [int(line["class_id"]) for line in lines]
    for pair in _matched_pairs(groups, classes, scale, gap_m, limit_px, radius_px, ref.tile_px):
        owners = {node_of[e.line, e.side] for e in pair.ends if (e.line, e.side) in node_of}
        if loose(pair) and len(owners) <= 1:
            if owners:
                alternatives[owners.pop()].append(len(conns))
            else:
                active.add(len(conns))
            conns.append(pair)
    active, final = _settle(conns, active, alternatives, paths, ref.tile_px / 8, contains)

    def neighbor(end):
        return final[end.line][1] if end.side == 0 else final[end.line][-2]

    links = {}
    junction_legs = defaultdict(list)
    junction_counts = defaultdict(int)
    for pos in sorted(active):
        conn = conns[pos]
        if conn.merge:
            a, b = conn.ends
            bridge = neighbor(a), conn.vertex, neighbor(b)
            links[a.line, a.side] = a, b, bridge
            links[b.line, b.side] = b, a, bridge[::-1]
        else:
            for end in conn.ends:
                junction_legs[end.line].append((conn.vertex, neighbor(end)))
            junction_counts[conn.ends[0].line] += 1
    linked = sorted({line for line, _ in links})
    starts = [line for line in linked if (line, 0) not in links or (line, 1) not in links]
    visited = set()
    result = []
    for start in starts + linked:
        if start in visited:
            continue
        points, members, preview = _chain(start, final, links)
        visited.update(members)
        indices = sorted(members)
        ids = tuple(int(lines[index]["id"]) for index in indices)
        tiles = tuple(sorted(set().union(*(provenance[index] for index in indices))))
        legs = tuple(leg for line in members for leg in junction_legs.get(line, ()))
        joins = len(preview) + sum(junction_counts[line] for line in members)
        longest = max(indices, key=lambda index: (_length(paths[index], scale), -index))
        result.append(BoundaryEdit(ids, points, preview + legs, tiles, joins, int(lines[longest]["class_id"])))
    for line, legs in junction_legs.items():
        if line not in visited:
            result.append(BoundaryEdit((int(lines[line]["id"]),), final[line], tuple(legs),
                                       tuple(sorted(provenance[line])), junction_counts[line],
                                       int(lines[line]["class_id"])))
    return result


def _distinct(path: Path) -> Path:
    """Drop repeated consecutive vertices so each segment has a direction."""
    return tuple(p for i, p in enumerate(path) if i == 0 or p != path[i - 1])


def _cached(contains: Callable[[Path], bool]) -> Callable[[Path], bool]:
    seen = {}

    def check(points: Path) -> bool:
        key = tuple(points)
        if key not in seen:
            seen[key] = contains(key)
        return seen[key]
    return check
