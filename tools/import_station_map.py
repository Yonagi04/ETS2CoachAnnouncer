"""Reproduce the bundled coordinates from the pinned Truck Dash map export.

Only this developer tool downloads data. coach.py always works offline.
The source data and generated TSV are covered by TRUCKDASH-LICENSE.txt.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import urllib.request

REVISION = "731cea845d3968e7e14a42105b2e7fd3142a5d14"
SOURCE = f"https://raw.githubusercontent.com/Nethercap/truck-companion/{REVISION}/docs/data/pois-ets2.json"
SHA256 = "9ec573ada367adf08c24549d6db52b204ec656204e01e9d9346d3d83030710be"
TABLES = (("line", "busStations", 223), ("tourist", "busTouristStops", 56), ("viewpoint", "viewpoints", 137))

def convert(raw):
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError("The map export does not match the pinned SHA-256")
    data = json.loads(raw)
    rows = ["# coach-stations-v1 ets2-1.62", "# Source and license: NOTICE-STATION-MAP.txt"]
    for kind, table, expected in TABLES:
        count = 0
        for stop, coordinates in sorted(data[table].items()):
            if not re.fullmatch(r"[a-z0-9_.-]{1,96}", stop) or len(coordinates) < 2:
                raise ValueError(f"Invalid stop: {stop}")
            x, z = coordinates[:2]
            if any(not isinstance(v, (int, float)) or not math.isfinite(v) or abs(v) >= 10000000 for v in (x, z)):
                raise ValueError(f"Invalid coordinates: {stop}")
            rows.append(f"{kind}\t{stop}\t{x:g}\t{z:g}")
            count += 1
        if count != expected:
            raise ValueError(f"Unexpected {kind} count: {count}")
    return "\n".join(rows) + "\n"

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="use a local copy of the pinned JSON")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1]/"station-map-ets2-1.62.tsv")
    args = parser.parse_args()
    if args.input:
        raw = args.input.read_bytes()
    else:
        with urllib.request.urlopen(SOURCE, timeout=30) as response:
            raw = response.read(8*1024*1024+1)
    result = convert(raw)
    args.output.write_text(result, encoding="utf-8")
    print(f"Wrote 416 coordinates to {args.output}")

if __name__ == "__main__":
    main()
