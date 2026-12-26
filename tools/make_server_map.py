"""Regenerate the SVG outline embedded in python/server_map.py.

Input: Natural Earth 110m land polygons (public domain), e.g.
ne_110m_land.geojson — download it yourself, this script never fetches.
The data is untrusted: run with `python3.12 -I` and pass paths as arguments.

Usage: python3.12 -I make_server_map.py /path/to/ne_110m_land.geojson [out.txt]

Prints the path string (and writes it to out.txt when given) for pasting
into the OUTLINE constant of python/server_map.py.
"""
import json
import sys

# The view box: North America and its neighbours.
LON0, LON1 = -170.0, -50.0
LAT0, LAT1 = 8.0, 76.0
W, H = 600.0, 390.0
TOL = 0.25          # Douglas-Peucker tolerance in degrees
MIN_PTS = 5         # drop rings simpler than this after clipping/simplifying


def proj(lon, lat):
    x = (lon - LON0) / (LON1 - LON0) * W
    y = (LAT1 - lat) / (LAT1 - LAT0) * H
    return x, y


def inside(p):
    return LON0 <= p[0] <= LON1 and LAT0 <= p[1] <= LAT1


def intersect(p, q, bound, axis):
    """Where segment p->q crosses the clipping boundary `bound` on `axis`."""
    if axis == 0:
        if q[0] == p[0]:
            return p
        t = (bound - p[0]) / (q[0] - p[0])
        return (bound, p[1] + t * (q[1] - p[1]))
    if q[1] == p[1]:
        return p
    t = (bound - p[1]) / (q[1] - p[1])
    return (p[0] + t * (q[0] - p[0]), bound)


def clip_ring(ring):
    """Sutherland-Hodgman clip of one closed ring to the view box."""
    out = list(ring)
    for axis, bound in ((0, LON0), (0, LON1), (1, LAT0), (1, LAT1)):
        inp, out = out, []
        if not inp:
            break
        for i in range(len(inp) - 1):
            p, q = inp[i], inp[i + 1]
            pi, qi = inside(p), inside(q)
            if pi:
                out.append(p)
                if not qi:
                    out.append(intersect(p, q, bound, axis))
            elif qi:
                out.append(intersect(p, q, bound, axis))
                out.append(q)
    return out


def dp_simplify(points, tol):
    """Douglas-Peucker simplification of an open polyline (in degrees)."""
    if len(points) < 3:
        return points
    keep = {0, len(points) - 1}

    def rec(first, last):
        ax, ay = points[first]
        bx, by = points[last]
        dx, dy = bx - ax, by - ay
        denom = (dx * dx + dy * dy) ** 0.5 or 1e-12
        dmax, index = 0.0, 0
        for i in range(first + 1, last):
            px, py = points[i]
            d = abs(dy * (px - ax) - dx * (py - ay)) / denom
            if d > dmax:
                dmax, index = d, i
        if dmax > tol:
            rec(first, index)
            rec(index, last)
        else:
            keep.add(index)

    sys.setrecursionlimit(100000)
    rec(0, len(points) - 1)
    return [p for i, p in enumerate(points) if i in keep]


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else None
    with open(src, encoding="utf-8") as f:
        data = json.load(f)
    rings = []
    for feat in data.get("features") or []:
        geom = feat.get("geometry") or {}
        polys = geom.get("coordinates")
        if geom.get("type") == "Polygon":
            polys = [polys]          # one polygon: wrap its rings
        if not polys:
            continue
        for poly in polys:
            for ring in poly:
                if len(ring) < 4:
                    continue
                lons = [p[0] for p in ring]
                lats = [p[1] for p in ring]
                if max(lons) < LON0 or min(lons) > LON1:
                    continue
                if max(lats) < LAT0 or min(lats) > LAT1:
                    continue
                clipped = clip_ring(ring)
                if len(clipped) < MIN_PTS:
                    continue
                simple = dp_simplify(clipped, TOL)
                if len(simple) < MIN_PTS:
                    continue
                rings.append(simple)
    parts = []
    for ring in rings:
        pts = [proj(lon, lat) for lon, lat in ring]
        parts.append("M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in pts) + " Z")
    path = " ".join(parts)
    print(f"rings: {len(rings)}  chars: {len(path)}", file=sys.stderr)
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(path)
    else:
        print(path)


if __name__ == "__main__":
    main()