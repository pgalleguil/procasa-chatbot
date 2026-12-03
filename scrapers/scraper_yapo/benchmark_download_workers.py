"""Benchmark the bounded download pool with simulated, local-only responses."""
from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

from .download_concurrency import OrderedDownloadPrefetcher


def benchmark(*, items: int = 120, delay_ms: int = 25, runs: int = 3) -> dict:
    if items < 1 or delay_ms < 0 or runs < 1:
        raise ValueError("items y runs deben ser positivos; delay-ms no puede ser negativo.")
    results = {}
    for workers in (1, 2, 4):
        samples = []
        for repetition in range(runs):
            rows = [{"listing_id": str(10000000 + i)} for i in range(items)]

            def simulated_response(row):
                time.sleep(delay_ms / 1000)
                return {"listing_id": row["listing_id"], "status": 200, "source": "simulated"}

            started = time.perf_counter()
            ordered = []
            with OrderedDownloadPrefetcher(rows, simulated_response, workers=workers) as pool:
                for row in rows:
                    pool.refill()
                    ordered.append(pool.get(row["listing_id"]))
            elapsed = time.perf_counter() - started
            if [row["listing_id"] for row in ordered] != [row["listing_id"] for row in rows]:
                raise RuntimeError("El benchmark alteró el orden de las fichas.")
            samples.append(elapsed)
        median = statistics.median(samples)
        results[str(workers)] = {
            "workers": workers,
            "runs_seconds": [round(value, 4) for value in samples],
            "median_seconds": round(median, 4),
            "requests_per_second": round(items / median, 2),
            "simulated_items": items,
            "request_delay_ms": delay_ms,
        }
    one_worker = results["1"]["median_seconds"]
    for value in results.values():
        value["speedup_vs_1_worker"] = round(one_worker / value["median_seconds"], 2) if value["median_seconds"] else None
    return {
        "mode": "simulated_responses_no_network",
        "workers_tested": [1, 2, 4],
        "runs_per_worker": runs,
        "items_per_run": items,
        "results": results,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--items", type=int, default=120)
    parser.add_argument("--delay-ms", type=int, default=25)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    result = benchmark(items=args.items, delay_ms=args.delay_ms, runs=args.runs)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
