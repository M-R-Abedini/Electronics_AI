"""Compare benchmark runs that differ only by placement seed, plus any ablation runs.

Usage:
    python scripts/bench_noise_compare.py --seeds A.json B.json C.json [--ablation NAME=X.json ...]

For each board, prints coverage / lint_raw / DRC for every seed run, the seed spread
(max - min), and for each ablation the delta against the seed mean, flagged when it
lies outside the seed range ("real") or inside it ("noise").
Measurement only; no engine code is touched.
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path


def _load(path: str) -> dict[str, dict]:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    return {b["board_id"]: b.get("eai") or {} for b in d.get("boards", [])}


def _metric(eai: dict, key: str) -> float | None:
    v = eai.get(key)
    if v is None:
        return None
    return round(float(v) * 100.0, 1) if key == "route_coverage" else round(float(v), 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", nargs="+", required=True, help="Runs of the same engine with different seeds")
    ap.add_argument("--ablation", nargs="*", default=[], help="NAME=path.json")
    args = ap.parse_args()

    seeds = [_load(p) for p in args.seeds]
    abl = {}
    for spec in args.ablation:
        name, path = spec.split("=", 1)
        abl[name] = _load(path)
    boards = sorted(set().union(*[set(s) for s in seeds]))

    for key, label in (("route_coverage", "coverage %"), ("lint_raw_score", "lint_raw")):
        print(f"\n## {label}\n")
        head = "| board | " + " | ".join(f"s{i}" for i in range(len(seeds))) + " | spread |"
        head += "".join(f" {n} Δ |" for n in abl)
        print(head)
        print("|" + "---|" * (2 + len(seeds) + len(abl)))
        spreads = []
        for bid in boards:
            vals = [_metric(s.get(bid, {}), key) for s in seeds]
            have = [v for v in vals if v is not None]
            spread = round(max(have) - min(have), 1) if len(have) > 1 else None
            if spread is not None:
                spreads.append(spread)
            row = f"| {bid} | " + " | ".join("—" if v is None else f"{v}" for v in vals) + f" | {spread} |"
            for run in abl.values():
                v = _metric(run.get(bid, {}), key)
                if v is None or not have:
                    row += " — |"
                    continue
                mean = statistics.mean(have)
                tag = "real" if (v > max(have) or v < min(have)) else "noise"
                row += f" {v - mean:+.1f} ({tag}) |"
            print(row)
        if spreads:
            print(f"\nmedian spread {statistics.median(spreads):.1f}, max spread {max(spreads):.1f}")


if __name__ == "__main__":
    main()
