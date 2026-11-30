"""Compute an independent-label confusion matrix from the human review CSV."""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scrapers.scraper_yapo.stratified_pilot import calculate_confusion_matrix


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Matriz de confusión Yapo desde una muestra adjudicada independientemente.")
    parser.add_argument("review_csv", type=Path, help="CSV de revisión con human_label completado por el revisor.")
    parser.add_argument("--output", type=Path, default=None, help="JSON destino; por defecto imprime el resultado.")
    args = parser.parse_args(argv)
    with args.review_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    result = calculate_confusion_matrix(rows)
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(payload, encoding="utf-8")
    else:
        print(payload)
    return 0 if result["status"] == "CALCULATED" else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
