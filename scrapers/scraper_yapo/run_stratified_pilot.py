"""Execute the 300-record read-only PROCASA Yapo validation pilot."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.proxy_manager import ProxyManager
from scrapers.scraper_yapo.stratified_pilot import run_stratified_pilot


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Piloto Yapo estratificado (5 comunas × casas/departamentos × venta/arriendo), solo lectura."
    )
    parser.add_argument("--output-dir", default=os.getenv("TEMP", "."), help="Carpeta externa al repositorio para datos del piloto.")
    parser.add_argument("--html-cache-dir", default="", help="Caché histórica de HTML; se reutiliza sin sobrescribir.")
    parser.add_argument("--target-per-stratum", type=int, default=15)
    parser.add_argument("--candidate-pool-size", type=int, default=100)
    parser.add_argument("--historical-control-per-stratum", type=int, default=3)
    parser.add_argument("--max-pages", type=int, default=8)
    parser.add_argument("--inter-stratum-delay-seconds", type=float, default=30.0)
    parser.add_argument("--batch-id", default="yapo_pilot_300")
    parser.add_argument("--human-review-size", type=int, default=60)
    parser.add_argument("--human-review-seed", type=int, default=220)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    config = AppConfig()
    if args.html_cache_dir:
        config.html_dumps_dir = Path(args.html_cache_dir).expanduser()
    proxy_manager = ProxyManager.from_config(config)
    if not config.mongo_uri:
        raise SystemExit("MONGO_URI ausente: no es posible priorizar anuncios nuevos con una deduplicación verificable.")
    if not proxy_manager.has_proxies() or proxy_manager.provider != "flashproxy":
        raise SystemExit("FlashProxy no está configurado como transporte Yapo; no se hará conexión directa ni con un proveedor alternativo.")
    result = run_stratified_pilot(
        config,
        args.output_dir,
        target_per_stratum=args.target_per_stratum,
        candidate_pool_size=args.candidate_pool_size,
        historical_control_per_stratum=args.historical_control_per_stratum,
        max_pages=args.max_pages,
        inter_stratum_delay_seconds=args.inter_stratum_delay_seconds,
        batch_id=args.batch_id,
        human_review_size=args.human_review_size,
        human_review_seed=args.human_review_seed,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("sample_complete") and result.get("qa_verdict") == "PASSED_QA" else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
