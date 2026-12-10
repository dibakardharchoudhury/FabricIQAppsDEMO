"""Build a bounded assumed-routing model from the exact published reference PLY."""
import argparse
import hashlib
import heapq
import json
import math
import struct
from pathlib import Path


def prepare(path: Path) -> dict:
    if hashlib.sha256(path.read_bytes()).hexdigest() != "3dd51b37ccbc7f46ca067b1cfd166705a8634d5c0d0c536c33b5ff8f2cc0da05":
        raise ValueError("Expected the verified Lauvastolvatnet reference mesh.")
    with path.open("rb") as source:
        header = []
        while True:
            line = source.readline().decode("ascii").strip()
            header.append(line)
            if line == "end_header":
                break
        vertices = int(next(line.split()[-1] for line in header if line.startswith("element vertex")))
        faces = int(next(line.split()[-1] for line in header if line.startswith("element face")))
        points = [struct.unpack("<ddd", source.read(24)) for _ in range(vertices)]
        minimum = [min(point[axis] for point in points) for axis in range(3)]
        maximum = [max(point[axis] for point in points) for axis in range(3)]
        origin = [(minimum[0] + maximum[0]) / 2, (minimum[1] + maximum[1]) / 2, minimum[2]]
        groups, vertex_cells, representatives, cells, neighbours = {}, [], [], [], []
        for index, (x, y, _) in enumerate(points):
            key = (math.floor((x - minimum[0]) / 400), math.floor((y - minimum[1]) / 400))
            if key not in groups:
                groups[key] = len(cells)
                representatives.append(index)
                cells.append({"areaM2": 0, "elevation": 0, "slopeDegrees": 0,
                              "coverAreas": {}, "receiver": -1, "contributingM2": 0, "travelHours": 0.5})
                neighbours.append(set())
            vertex_cells.append(groups[key])
        edges = {}
        for _ in range(faces):
            if source.read(1) != b"\x03":
                raise ValueError("Expected triangular PLY.")
            triangle = struct.unpack("<III", source.read(12))
            count = source.read(1)[0]
            source.read(count * 4)
            count = source.read(1)[0]
            source.read(count * 4)
            code, _filled = struct.unpack("<iB", source.read(5))
            cover = "water" if code in (81, 82) else "forest" if 3000 <= code < 4000 else (
                "wetland" if code == 60 else "rock" if code in (10, 5051, 5052) else "grass")
            a, b, c = [points[index] for index in triangle]
            dx1, dy1, dz1 = [b[axis] - a[axis] for axis in range(3)]
            dx2, dy2, dz2 = [c[axis] - a[axis] for axis in range(3)]
            determinant = dx1 * dy2 - dx2 * dy1
            area = abs(determinant) / 2
            slope = math.degrees(math.atan(math.hypot(
                (dz1 * dy2 - dz2 * dy1) / determinant, (dx1 * dz2 - dx2 * dz1) / determinant)))
            for index in triangle:
                cell = cells[vertex_cells[index]]
                cell["areaM2"] += area / 3
                cell["elevation"] += points[index][2] * area / 3
                cell["slopeDegrees"] += slope * area / 3
                cell["coverAreas"][cover] = cell["coverAreas"].get(cover, 0) + area / 3
            for i, j in ((triangle[0], triangle[1]), (triangle[1], triangle[2]), (triangle[2], triangle[0])):
                edge = tuple(sorted((i, j)))
                edges[edge] = edges.get(edge, 0) + 1
                left, right = vertex_cells[i], vertex_cells[j]
                if left != right:
                    neighbours[left].add(right)
                    neighbours[right].add(left)
        if source.read(1):
            raise ValueError("Unexpected trailing PLY bytes.")
    # This point is inside NVE lake 1885; it is deliberately NOT a surveyed outlet.
    lake_point = (30766.77575065767, 6625036.96)
    outlet_vertex = min(range(vertices), key=lambda index: math.dist(points[index][:2], lake_point))
    outlet = vertex_cells[outlet_vertex]
    representatives[outlet] = outlet_vertex
    boundary_edges = [edge for edge, count in edges.items() if count == 1]
    boundary_neighbours = {}
    for a, b in boundary_edges:
        boundary_neighbours.setdefault(a, []).append(b)
        boundary_neighbours.setdefault(b, []).append(a)
    if any(len(values) != 2 for values in boundary_neighbours.values()):
        raise ValueError("Reference boundary is not one closed ring.")
    first = min(boundary_neighbours)
    boundary, previous, current = [first], None, first
    while True:
        following = next(index for index in boundary_neighbours[current] if index != previous)
        boundary.append(following)
        if following == first:
            break
        previous, current = current, following
        if len(boundary) > len(boundary_edges):
            raise ValueError("Invalid reference boundary.")
    if len(boundary) != len(boundary_edges) + 1:
        raise ValueError("Multiple reference boundary rings are unsupported.")
    distance = [math.inf] * len(cells)
    distance[outlet] = 0
    queue = [(0, outlet)]
    while queue:
        cost, index = heapq.heappop(queue)
        if cost != distance[index]:
            continue
        for neighbour in sorted(neighbours[index]):
            length = math.dist(points[representatives[index]][:2], points[representatives[neighbour]][:2])
            candidate = cost + max(length, 1)
            if candidate < distance[neighbour]:
                distance[neighbour] = candidate
                cells[neighbour]["receiver"] = index
                cells[neighbour]["travelHours"] = max(0.2, length / 350 + 0.1)
                heapq.heappush(queue, (candidate, neighbour))
    if not all(math.isfinite(value) for value in distance):
        raise ValueError("Assumed drainage area has disconnected control cells.")
    cover_area = dict.fromkeys(("forest", "grass", "wetland", "rock", "water"), 0)
    for cell in cells:
        cell["elevation"] /= cell["areaM2"]
        cell["slopeDegrees"] /= cell["areaM2"]
        cell["cover"] = max(cell.pop("coverAreas").items(), key=lambda entry: entry[1])[0]
        cell["contributingM2"] = cell["areaM2"]
        cover_area[cell["cover"]] += cell["areaM2"]
    descending = sorted(range(len(cells)), key=lambda index: (-distance[index], index))
    for index in descending:
        if cells[index]["receiver"] >= 0:
            cells[cells[index]["receiver"]]["contributingM2"] += cells[index]["contributingM2"]
    area = sum(cell["areaM2"] for cell in cells)
    def local(index):
        x, y, z = points[index]
        return [x - origin[0], z - origin[2], -(y - origin[1])]
    return {
        "meshSha256": "3dd51b37ccbc7f46ca067b1cfd166705a8634d5c0d0c536c33b5ff8f2cc0da05",
        "positions": [value for index in representatives for value in local(index)],
        "vertexCells": vertex_cells,
        "boundaryPositions": [value for index in boundary for value in local(index)],
        "cells": cells, "descending": descending, "outlet": outlet, "areaM2": area,
        "coverAreaM2": cover_area,
        "streams": [index for index in descending if cells[index]["receiver"] >= 0 and cells[index]["contributingM2"] >= area * 0.012],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mesh", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = prepare(args.mesh)
    args.out.write_text(json.dumps(result, separators=(",", ":"), allow_nan=False) + "\n", encoding="utf-8")
    print(f"Prepared {len(result['cells'])} assumed routing cells over {result['areaM2'] / 1e6:.6f} km2.")
