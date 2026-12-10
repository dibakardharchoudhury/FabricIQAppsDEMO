"""Read ELVIS geometry without GIS dependencies; never bridge missing river links."""
import collections
import hashlib
import math
import sqlite3
import struct
from pathlib import Path


RIVER_HASH = "1426c1c32eb2227126171a7e2cc842fa4049043384f7d2609f69936c94ec5d1b"
LAKE_ID = 1885
CAPTURE_METRES = 50
ENDPOINT_DECIMALS = 3


def read_geometry(blob):
    if blob[:2] != b"GP" or blob[2] != 0 or blob[3] & 0x30:
        raise ValueError("Unsupported or empty GeoPackage geometry.")
    endian = "<" if blob[3] & 1 else ">"
    if struct.unpack_from(endian + "i", blob, 4)[0] != 25833:
        raise ValueError("NVE coordinates must be EPSG:25833.")
    offset = 8 + {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[(blob[3] >> 1) & 7]

    def wkb(at):
        order = "<" if blob[at] == 1 else ">"
        kind, count = struct.unpack_from(order + "II", blob, at + 1)
        at += 9
        if kind == 2:
            return [list(struct.iter_unpack(order + "dd", blob[at:at + count * 16]))], at + count * 16
        if kind not in (3, 5, 6):
            raise ValueError("Only 2D NVE polylines and polygons are supported.")
        values = []
        for _ in range(count):
            if kind == 3:
                size = struct.unpack_from(order + "I", blob, at)[0]
                at += 4
                values.append(list(struct.iter_unpack(order + "dd", blob[at:at + size * 16])))
                at += size * 16
            else:
                children, at = wkb(at)
                values.extend(children)
        return values, at

    result, end = wkb(offset)
    if end != len(blob) or any(not math.isfinite(value) for line in result for point in line for value in point):
        raise ValueError("Invalid NVE geometry body.")
    return result


def read_rivers(path: Path):
    if hashlib.sha256(path.read_bytes()).hexdigest() != RIVER_HASH:
        raise ValueError("Expected the preserved NVE ELVIS snapshot; review changed data before regenerating.")
    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as db:
        rows = db.execute("SELECT objectid, geom, objekttype, vatnlnr, strekninglnr FROM features ORDER BY objectid")
        result = []
        for oid, blob, kind, lake, reach in rows:
            lines = read_geometry(blob)
            if len(lines) != 1 or len(lines[0]) < 2:
                raise ValueError(f"NVE reach {oid}: disconnected multipart/empty geometry.")
            result.append(dict(objectId=oid, kind=kind, lakeId=lake, reachId=reach, points=lines[0]))
    return result


def endpoint(point):
    return tuple(round(value, ENDPOINT_DECIMALS) for value in point[:2])


def directed_network(reaches):
    """Validate source coordinate order, never infer directions from a shortest path."""
    starts = collections.defaultdict(list)
    for index, reach in enumerate(reaches):
        starts[endpoint(reach["points"][0])].append(index)
    receivers = []
    for index, reach in enumerate(reaches):
        following = starts[endpoint(reach["points"][-1])]
        if index in following or len(following) > 1:
            raise ValueError(f"Ambiguous downstream direction at NVE reach {reach['objectId']}.")
        receivers.append(following[0] if following else -1)
    order, state = [], [0] * len(reaches)

    def visit(index):
        if state[index] == 1:
            raise ValueError("Cyclic NVE river directions.")
        if state[index] == 2:
            return
        state[index] = 1
        if receivers[index] >= 0:
            visit(receivers[index])
        state[index] = 2
        order.append(index)
    for index in range(len(reaches)):
        visit(index)
    return receivers, list(reversed(order))


class TerrainSurface:
    def __init__(self, points, triangles):
        self.points = points
        self.bins = collections.defaultdict(list)
        self.areas = [0.0] * len(points)
        self.slopes = [0.0] * len(points)
        self.neighbours = [set() for _ in points]
        for vertices in triangles:
            a, b, c = [points[index] for index in vertices]
            ux, uy, uz = (b[i] - a[i] for i in range(3))
            vx, vy, vz = (c[i] - a[i] for i in range(3))
            determinant = ux * vy - vx * uy
            area = abs(determinant) / 2
            slope = math.degrees(math.atan(math.hypot((uz * vy - vz * uy) / determinant,
                                                     (ux * vz - vx * uz) / determinant)))
            for index in vertices:
                self.areas[index] += area / 3
                self.slopes[index] += slope * area / 3
                self.neighbours[index].update(other for other in vertices if other != index)
            for x in range(math.floor(min(a[0], b[0], c[0]) / 100), math.floor(max(a[0], b[0], c[0]) / 100) + 1):
                for y in range(math.floor(min(a[1], b[1], c[1]) / 100), math.floor(max(a[1], b[1], c[1]) / 100) + 1):
                    self.bins[x, y].append(vertices)

    def height(self, point):
        x, y = point
        for vertices in self.bins[math.floor(x / 100), math.floor(y / 100)]:
            a, b, c = [self.points[index] for index in vertices]
            determinant = (b[1] - c[1]) * (a[0] - c[0]) + (c[0] - b[0]) * (a[1] - c[1])
            u = ((b[1] - c[1]) * (x - c[0]) + (c[0] - b[0]) * (y - c[1])) / determinant
            v = ((c[1] - a[1]) * (x - c[0]) + (a[0] - c[0]) * (y - c[1])) / determinant
            if min(u, v, 1 - u - v) >= -1e-8:
                return u * a[2] + v * b[2] + (1 - u - v) * c[2]
        return None


def point_segment_distance(point, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    denominator = dx * dx + dy * dy
    t = max(0, min(1, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / denominator)) if denominator else 0
    return math.hypot(point[0] - a[0] - t * dx, point[1] - a[1] - t * dy)


def select_network(reaches, surface):
    receivers, order = directed_network(reaches)
    lake = {index for index, reach in enumerate(reaches) if reach["lakeId"] == LAKE_ID}
    terminals = [index for index in lake if receivers[index] not in lake]
    if not lake or len(terminals) != 1:
        raise ValueError("Lake 1885 must have one unambiguous source-network exit.")
    outlet = terminals[0]
    target, validated, rejected = {}, set(), collections.Counter()
    drops = {}
    for index in reversed(order):
        reach = reaches[index]
        heights = [surface.height(point) for point in reach["points"]]
        if any(value is None for value in heights):
            rejected["outsideTerrain"] += 1
            target[index] = False
            continue
        drop = heights[0] - heights[-1]
        drops[index] = drop
        # A >10 m rise contradicts the historical mesh at twice its fitting tolerance.
        if drop < -10:
            rejected["uphillOver10m"] += 1
            target[index] = False
            continue
        downstream = receivers[index]
        target[index] = index == outlet or downstream >= 0 and target.get(downstream, False)
        if target[index]:
            validated.add(index)
    if not lake <= validated:
        raise ValueError("Lake centerlines have incomplete or terrain-inconsistent connectivity.")
    downstream = receivers[outlet]
    drop = 0.0
    downstream_count = 0
    while downstream >= 0 and downstream_count < len(reaches):
        if downstream not in drops:
            break
        drop += drops[downstream]
        downstream_count += 1
        if drop > 10:
            break
        downstream = receivers[downstream]
    if drop <= 10:
        raise ValueError("Cannot corroborate lake exit direction with a descending downstream river.")
    return validated, outlet, receivers, order, dict(rejected), drops


def build_routing(points, triangles, vertex_covers, rivers_path, origin):
    reaches = read_rivers(rivers_path)
    surface = TerrainSurface(points, triangles)
    selected, outlet, receivers, order, rejected, drops = select_network(reaches, surface)
    segments = collections.defaultdict(list)
    for index, reach in enumerate(reaches):
        for a, b in zip(reach["points"], reach["points"][1:]):
            for x in range(math.floor((min(a[0], b[0]) - CAPTURE_METRES) / 100),
                           math.floor((max(a[0], b[0]) + CAPTURE_METRES) / 100) + 1):
                for y in range(math.floor((min(a[1], b[1]) - CAPTURE_METRES) / 100),
                               math.floor((max(a[1], b[1]) + CAPTURE_METRES) / 100) + 1):
                    segments[x, y].append((index, a, b))
    assignments = [-1] * len(points)
    processed = [False] * len(points)
    for vertex in sorted(range(len(points)), key=lambda index: (points[index][2], index)):
        point = points[vertex]
        nearest = min(((point_segment_distance(point, a, b), index) for index, a, b
                       in segments[math.floor(point[0] / 100), math.floor(point[1] / 100)]), default=(math.inf, -1))
        if nearest[0] <= CAPTURE_METRES:
            assignments[vertex] = nearest[1] if nearest[1] in selected else -1
        else:
            lower = [index for index in surface.neighbours[vertex] if points[index][2] < point[2]]
            if lower:
                following = max(lower, key=lambda index: (point[2] - points[index][2]) / math.dist(point[:2], points[index][:2]))
                if not processed[following]:
                    raise ValueError("Unordered downhill terrain route.")
                assignments[vertex] = assignments[following]
        processed[vertex] = True
    included = sorted(selected)
    river_cells = {index: at for at, index in enumerate(included)}
    cells, positions, paths = [], [], []

    def local(point):
        return [point[0] - origin[0], point[2] - origin[2], -(point[1] - origin[1])]
    for index in included:
        reach = reaches[index]
        length = sum(math.dist(a, b) for a, b in zip(reach["points"], reach["points"][1:]))
        heights = [surface.height(point) for point in reach["points"]]
        cells.append(dict(areaM2=0, elevation=sum(heights) / len(heights), slopeDegrees=0, cover="water",
                          receiver=-1 if index == outlet else river_cells[receivers[index]],
                          contributingM2=0, travelHours=max(0.2, length / 350 + 0.1)))
        marker = reach["points"][-1] if index == outlet else reach["points"][len(heights) // 2]
        positions.extend(local((*marker, surface.height(marker))))
        draped = []
        for a, b in zip(reach["points"], reach["points"][1:]):
            steps = max(1, math.ceil(math.dist(a, b) / 25))
            for step in range(steps):
                point = tuple(a[axis] + (b[axis] - a[axis]) * step / steps for axis in range(2))
                draped.extend(local((*point, surface.height(point))))
        last = reach["points"][-1]
        draped.extend(local((*last, surface.height(last))))
        paths.append(dict(cell=river_cells[index], objectId=reach["objectId"], reachId=reach["reachId"],
                          kind=reach["kind"], positions=draped, dropM=drops[index]))
    groups, vertex_cells = {}, [-1] * len(points)
    for vertex, reach in enumerate(assignments):
        if reach < 0:
            continue
        point = points[vertex]
        key = (math.floor(point[0] / 400), math.floor(point[1] / 400), reach)
        if key not in groups:
            groups[key] = len(cells)
            cells.append(dict(areaM2=0, elevation=0, slopeDegrees=0, coverAreas=collections.defaultdict(float),
                              receiver=river_cells[reach], contributingM2=0, travelHours=0.5))
            positions.extend(local(point))
        index = groups[key]
        vertex_cells[vertex] = index
        cell = cells[index]
        cell["areaM2"] += surface.areas[vertex]
        cell["elevation"] += point[2] * surface.areas[vertex]
        cell["slopeDegrees"] += surface.slopes[vertex]
        cell["coverAreas"][vertex_covers[vertex]] += surface.areas[vertex]
    for cell in cells[len(included):]:
        cell["elevation"] /= cell["areaM2"]
        cell["slopeDegrees"] /= cell["areaM2"]
        cell["cover"] = max(cell.pop("coverAreas").items(), key=lambda entry: entry[1])[0]
        cell["contributingM2"] = cell["areaM2"]
    descending = list(range(len(included), len(cells))) + [river_cells[index] for index in order if index in selected]
    for index in descending:
        receiver = cells[index]["receiver"]
        if receiver >= 0:
            cells[receiver]["contributingM2"] += cells[index]["contributingM2"]
    area = sum(cell["areaM2"] for cell in cells)
    total = sum(surface.areas)
    cover_area = dict.fromkeys(("forest", "grass", "wetland", "rock", "water"), 0)
    for cell in cells:
        cover_area[cell["cover"]] += cell["areaM2"]
    return dict(cells=cells, positions=positions, vertexCells=vertex_cells, descending=descending,
                outlet=river_cells[outlet], streams=list(range(len(included))), areaM2=area, coverAreaM2=cover_area,
                rivers=paths, routing=dict(kind="nve-elvis", sourceSha256=hashlib.sha256(rivers_path.read_bytes()).hexdigest(),
                                          sourceReaches=len(reaches), connectedReaches=len(selected),
                                          referenceAreaM2=total, excludedAreaM2=total-area, rejected=rejected,
                                          terrainDirectionChecks=sum(drops[index] > 10 for index in selected),
                                          captureMetres=CAPTURE_METRES, lakeId=LAKE_ID))
