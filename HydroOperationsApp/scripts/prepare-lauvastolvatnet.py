"""Build NVE ELVIS routing and partial DEM response areas for the reference PLY."""
import argparse
import hashlib
import json
import struct
from pathlib import Path
from nve_routing import build_routing


def prepare(path: Path, rivers: Path) -> dict:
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
        triangles = []
        vertex_covers = [{} for _ in points]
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
            dx1, dy1 = [b[axis] - a[axis] for axis in range(2)]
            dx2, dy2 = [c[axis] - a[axis] for axis in range(2)]
            determinant = dx1 * dy2 - dx2 * dy1
            area = abs(determinant) / 2
            for index in triangle:
                classes = vertex_covers[index]
                classes[cover] = classes.get(cover, 0) + area / 3
            triangles.append(triangle)
            for i, j in ((triangle[0], triangle[1]), (triangle[1], triangle[2]), (triangle[2], triangle[0])):
                edge = tuple(sorted((i, j)))
                edges[edge] = edges.get(edge, 0) + 1
        if source.read(1):
            raise ValueError("Unexpected trailing PLY bytes.")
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
    model = build_routing(points, triangles, [max(covers, key=covers.get) for covers in vertex_covers], rivers, origin)
    def local(index):
        x, y, z = points[index]
        return [x - origin[0], z - origin[2], -(y - origin[1])]
    return {
        "meshSha256": "3dd51b37ccbc7f46ca067b1cfd166705a8634d5c0d0c536c33b5ff8f2cc0da05",
        "boundaryPositions": [value for index in boundary for value in local(index)],
        **model,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mesh", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--rivers", type=Path, default=Path(__file__).resolve().parent / "data/lauvastolvatnet-nve-rivers.gpkg")
    args = parser.parse_args()
    result = prepare(args.mesh, args.rivers)
    args.out.write_text(json.dumps(result, separators=(",", ":"), allow_nan=False) + "\n", encoding="utf-8")
    print(f"Prepared {len(result['rivers'])} connected NVE reaches and "
          f"{result['areaM2'] / 1e6:.6f} km2 of partial modeled response area; "
          f"{result['routing']['excludedAreaM2'] / 1e6:.6f} km2 excluded.")
