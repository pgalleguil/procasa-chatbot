"""Force-refresh historical Yapo tombstones without reading MongoDB or local HTML cache."""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.downloader import assess_yapo_availability, download_html, validate_html
from scrapers.scraper_yapo.proxy_manager import ProxyManager


def recheck_removed_ads(
    input_path: Path,
    output_dir: Path,
    *,
    config: AppConfig | None = None,
    proxy_manager: Any = None,
) -> dict[str, Any]:
    """Revisit only prior AD_REMOVED detail URLs using fresh FlashProxy responses.

    Fresh HTML is written under ``output_dir``; the historical cache is never read
    or replaced. No MongoDB connector is constructed by this module.
    """
    source_rows = json.loads(input_path.read_text(encoding="utf-8"))
    if not isinstance(source_rows, list):
        raise ValueError("El JSON de entrada debe contener una lista de publicaciones.")
    targets = [
        row for row in source_rows
        if str((row.get("classification") or {}).get("state") or "").upper() == "AD_REMOVED"
    ]
    if len(targets) != 4:
        raise ValueError(f"Se esperaban exactamente 4 anuncios AD_REMOVED; se encontraron {len(targets)}.")

    cfg = config or AppConfig()
    output_dir.mkdir(parents=True, exist_ok=True)
    # Keep every fresh response isolated from the pre-existing historical HTML.
    cfg.html_dumps_dir = output_dir / "fresh_html"
    cfg.ensure_layout()
    proxy = proxy_manager or ProxyManager.from_config(cfg)
    if not proxy.has_proxies() or proxy.provider != "flashproxy":
        raise RuntimeError("La reconsulta exige FlashProxy y se detuvo antes de abrir conexiones.")

    started = time.perf_counter()
    batch_id = "yapo_removed_recheck_20261130"
    results: list[dict[str, Any]] = []
    stopped_on_block = False
    for old in targets:
        url = str(old.get("url") or old.get("canonical_url") or "").strip()
        listing_id = str(old.get("listing_id") or "").strip()
        entry: dict[str, Any] = {
            "listing_id": listing_id,
            "url": url,
            "prior_state": "AD_REMOVED",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "force_refresh": True,
            "cache_read": False,
            "html_validation_status": "NOT_CHECKED",
            "availability_status": "NO_VERIFICADO",
            "availability_source": "flashproxy",
            "availability_checked_at": "",
            "availability_evidence": [],
            "http_status": None,
            "resolved_url": "",
            "portal_blocked": False,
            "error": "",
        }
        if not url.startswith("https://www.yapo.cl/") or not listing_id:
            entry["error"] = "invalid_listing_identity"
            results.append(entry)
            continue
        try:
            fresh = download_html(url, cfg, proxy, batch_id=batch_id, force_refresh=True)
            entry["http_status"] = fresh.status_code
            entry["resolved_url"] = str(getattr(fresh, "resolved_url", "") or url)
            entry["portal_blocked"] = bool(getattr(fresh, "blocked", False))
            if str(getattr(fresh, "fetch_source", "")) == "cache":
                entry["error"] = "unexpected_cache_response"
                results.append(entry)
                continue
            validation = validate_html(fresh.html)
            entry["html_validation_status"] = str(validation.get("status") or "INVALID")
            availability = assess_yapo_availability(
                fresh.html,
                fetch_source=str(getattr(fresh, "fetch_source", "unknown") or "unknown"),
                validation_status=entry["html_validation_status"],
                status_code=getattr(fresh, "status_code", None),
                flashproxy_verified=str(getattr(fresh, "proxy_provider", "")) == "flashproxy",
                detail_page=True,
            )
            entry.update({
                "availability_status": availability.get("availability_status", "NO_VERIFICADO"),
                "availability_source": availability.get("availability_source", "flashproxy"),
                "availability_checked_at": availability.get("availability_checked_at", ""),
                "availability_evidence": availability.get("availability_evidence", []),
            })
            if entry["html_validation_status"] == "BLOCKED" or entry["portal_blocked"]:
                stopped_on_block = True
                results.append(entry)
                break
        except Exception as exc:
            entry["error"] = type(exc).__name__
            if "BLOCKED" in str(exc).upper() or "429" in str(exc) or "403" in str(exc):
                entry["portal_blocked"] = True
                stopped_on_block = True
                results.append(entry)
                break
        results.append(entry)

    summary = {
        "input_path": str(input_path),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "expected_ads": 4,
        "attempted": len(results),
        "active": sum(row["availability_status"] == "ACTIVO" for row in results),
        "removed_confirmed_live": sum(row["availability_status"] == "DESACTIVADO" for row in results),
        "not_verified": sum(row["availability_status"] == "NO_VERIFICADO" for row in results),
        "stopped_on_portal_block": stopped_on_block,
        "mongo_reads": 0,
        "mongo_writes": 0,
        "historical_cache_reads": 0,
        "historical_cache_replacements": 0,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "fresh_html_dir": str(cfg.html_dumps_dir / batch_id),
        "results": results,
    }
    output_path = output_dir / "removed_ads_live_recheck.json"
    output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    summary["report_path"] = str(output_path)
    output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reconsulta en vivo cuatro anuncios históricos AD_REMOVED, sin caché ni MongoDB.")
    parser.add_argument("input_json", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    result = recheck_removed_ads(args.input_json, args.output_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["attempted"] == 4 and not result["stopped_on_portal_block"] else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
