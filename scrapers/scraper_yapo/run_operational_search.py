"""Exhaustive filtered Yapo collection; production writes are explicit by choosing this command."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import threading
from typing import Any, Callable
from datetime import datetime, timezone

from .config import AppConfig
from .mongo_store import MongoStore
from .pilot import run_search
from .search_config import SearchConfig
from .download_concurrency import DEFAULT_DOWNLOAD_WORKERS, normalize_download_workers
from .persistence_outbox import PersistentMongoOutbox, recover_outbox_directory


def run_operational_search(search: SearchConfig, config: AppConfig, *, dry_run: bool = False,
                           resume: bool = False,
                           stop_file: Path | None = None,
                           progress_callback: Callable[[dict[str, Any]], None] | None = None,
                           use_ai: bool = False,
                           ai_max_calls: int | None = None,
                           ai_max_budget_usd: float | None = None,
                           workers: int = DEFAULT_DOWNLOAD_WORKERS) -> dict[str, Any]:
    workers = normalize_download_workers(workers)
    if workers != 1:
        raise ValueError("La búsqueda operativa está fijada temporalmente en un trabajador de descarga.")
    if not search.live or any(value is not None for value in (
        search.max_pages, search.max_listings, search.candidate_pool_size,
    )):
        raise ValueError("La ejecución operativa exige todas las páginas y todos los anuncios, sin cuotas.")
    if not config.mongo_uri:
        raise RuntimeError("MONGO_URI requerido.")
    if (config.mongo_db, config.mongo_collection) != ("URLS", "propiedades_captacion"):
        raise RuntimeError("Destino incorrecto: configura MONGO_DB=URLS y CAPTACION_COLLECTION_NAME=propiedades_captacion.")
    from dataclasses import replace
    from .proxy_manager import ProxyManager
    from .request_control import ProxyRequestController
    proxy = ProxyManager.from_config(config)
    if not proxy.has_proxies() or proxy.provider != "flashproxy":
        raise RuntimeError("Se requiere el transporte autorizado configurado para Yapo.")
    config.yapo_proxy_max_in_flight = 1
    config.yapo_local_parse_workers = 4
    # Profile pages are not part of this operational path. Keep the opt-in
    # setting forcibly off so GUI or environment values cannot trigger them.
    config.yapo_profile_lookup_enabled = False
    config.yapo_profile_max_profiles = 0
    # Keep runtime artifacts outside the source checkout by default on Windows.
    # Explicit external paths remain supported, including the historical cache.
    import os
    from .config import HTML_DUMPS_DIR, REPORTS_DIR
    local_root = Path(os.getenv("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "PROCASA" / "Yapo"
    if hasattr(config, "html_dumps_dir") and Path(config.html_dumps_dir) == HTML_DUMPS_DIR:
        config.html_dumps_dir = local_root / "html_dumps"
    if hasattr(config, "reports_dir") and Path(config.reports_dir) == REPORTS_DIR:
        config.reports_dir = local_root / "reports"
    batch = search.batch_id or config.generate_batch_id()
    out = Path(search.output_dir or config.reports_dir / "operational_search")
    out.mkdir(parents=True, exist_ok=True)
    search = replace(search, batch_id=batch, output_dir=str(out))
    journal = out / f"yapo_operational_{batch}_checkpoint.jsonl"
    from .local_recovery import load_discovery_snapshot, scope_key
    manifest = out / f"yapo_operational_{batch}_manifest.json"
    recovered = {}
    recovery_snapshot = None
    if resume:
        if not manifest.is_file() or not journal.is_file():
            raise RuntimeError("No existe un checkpoint con manifiesto para reanudar.")
        saved_manifest = json.loads(manifest.read_text(encoding="utf-8"))
        if saved_manifest.get("scope") != scope_key(search):
            raise RuntimeError("Los filtros no coinciden con el lote guardado.")
        if str(saved_manifest.get("batch_id") or "") != batch:
            raise RuntimeError("El manifiesto no corresponde al lote solicitado.")
        recovery_snapshot = load_discovery_snapshot(
            out / f"yapo_search_{batch}_records.json",
            out / f"yapo_operational_{batch}_summary.json",
            journal,
            expected_scope=scope_key(search),
        )
        recovered = recovery_snapshot.pop("verified_records")
    elif manifest.exists() or journal.exists():
        raise RuntimeError("El lote ya existe; usa --resume tras confirmar acceso autorizado o un ID nuevo.")
    if not resume:
        manifest.write_text(json.dumps({"scope": scope_key(search), "batch_id": batch}, ensure_ascii=False), encoding="utf-8")
    store = MongoStore(config)
    counts = {"inserted": 0, "matched": 0, "modified": 0, "writes": 0,
              "pending": 0, "removed": 0, "outside_filter": 0, "write_errors": 0,
              "final_records": 0, "staged_candidates": 0, "dry_run_candidates": 0,
              "sync_pending": 0, "classified_saved": 0}
    errors: list[dict[str, str]] = []
    discovered_ids: set[str] = set()
    final_persistable_ids: set[str] = set()
    counts_lock = threading.RLock()
    journal_lock = threading.Lock()
    summary: dict[str, Any] = {}

    detail_done = 0
    classification_counts: dict[str, int] = {}
    def progress(event):
        if progress_callback:
            progress_callback(event)

    def increment_count(key: str, amount: int = 1) -> int:
        with counts_lock:
            counts[key] = int(counts.get(key) or 0) + amount
            return counts[key]

    outbox_dir = out / "mongo_outbox"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    outbox_path = outbox_dir / f"{batch}.jsonl"
    prior_outbox_recovery = ({"files_seen": 0, "operations_acknowledged": 0,
                              "publications_pending": 0, "technical_errors": 0}
                             if dry_run else recover_outbox_directory(outbox_dir, config, exclude=outbox_path))

    def outbox_progress(snapshot: dict[str, Any]) -> None:
        with counts_lock:
            counts["writes"] = int(snapshot.get("mongo_saved") or 0)
            counts["classified_saved"] = int(snapshot.get("mongo_classified_saved") or 0)
            counts["inserted"] = int(snapshot.get("mongo_inserted") or 0)
            counts["matched"] = int(snapshot.get("mongo_matched") or 0)
            counts["modified"] = int(snapshot.get("mongo_modified") or 0)
            counts["sync_pending"] = int(snapshot.get("sync_pending") or 0)
            counts["write_errors"] = int(snapshot.get("technical_errors") or 0)
        progress({
            "phase": "persistence", "stage": "storage",
            "mongo_connected": snapshot.get("mongo_connected"),
            "mongo_saved": snapshot.get("mongo_saved", 0),
            "mongo_classified_saved": snapshot.get("mongo_classified_saved", 0),
            "mongo_inserted": snapshot.get("mongo_inserted", 0),
            "mongo_matched": snapshot.get("mongo_matched", 0),
            "mongo_modified": snapshot.get("mongo_modified", 0),
            "sync_pending": snapshot.get("sync_pending", 0),
            "sync_pending_operations": snapshot.get("sync_pending_operations", 0),
            "technical_errors": snapshot.get("technical_errors", 0),
            "last_persistence_error_code": snapshot.get("last_persistence_error_code", ""),
        })

    outbox = PersistentMongoOutbox(
        outbox_path, config, enabled=not dry_run,
        on_change=outbox_progress, start_worker=not dry_run,
        store_factory=MongoStore,
    )

    def discovered_listing(record: dict[str, Any]) -> None:
        listing_id = str(record.get("listing_id") or MongoStore._listing_id_from_url(
            str(record.get("url") or "")
        ) or "")
        if not listing_id:
            raise ValueError("yapo_discovered_listing_without_id")
        with counts_lock:
            discovered_ids.add(listing_id)
        if not dry_run:
            outbox.enqueue("discovered", {**record, "listing_id": listing_id, "batch_id": batch})
        else:
            # Dry runs remain offline with respect to Mongo but still fsync
            # discovery evidence before the crawler requests another page.
            path = out / f"yapo_operational_{batch}_discovered.jsonl"
            line = (json.dumps({"phase": "discovered", "record": record},
                               ensure_ascii=False, default=str) + "\n").encode("utf-8")
            with path.open("ab") as handle:
                handle.write(line)
                handle.flush()
                import os
                os.fsync(handle.fileno())

    def checkpoint(record: dict[str, Any], phase: str) -> None:
        nonlocal detail_done
        # Persist local recovery evidence before touching Mongo. Do not write
        # preliminary classification: the batch correlation is not finished.
        line = json.dumps({"phase": phase, "record": record,
                           **({"supersedes_listing_id": str(record.get("listing_id_original") or "")}
                              if record.get("listing_id_corrected_from_url") else {})},
                          ensure_ascii=False, default=str) + "\n"
        with journal_lock:
            with journal.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                import os
                os.fsync(handle.fileno())
        if phase != "final":
            with counts_lock:
                detail_done += 1
                completed_details = detail_done
            if not dry_run and record.get("html_validation_status") == "OK":
                outbox.enqueue("progress", {**record, "batch_id": batch}, phase="extracted")
            progress({"phase": "processing", "stage": "details", "done": completed_details,
                      "downloaded": completed_details,
                      "total": summary.get("records_selected_for_processing", 0)})
            return
        state = (record.get("classification") or {}).get("state") or "PENDIENTE"
        with counts_lock:
            counts["final_records"] += 1
            classification_counts[state] = classification_counts.get(state, 0) + 1
            completed_classifications = counts["final_records"]
            class_snapshot = dict(classification_counts)
        progress({"stage": "classification", "classification_done": completed_classifications,
                  "classified": completed_classifications, "classes": class_snapshot})
        classification = record.get("classification") or {}
        listing_id = str(record.get("listing_id") or MongoStore._listing_id_from_url(
            str(record.get("url") or "")
        ) or "")
        validation_status = str(record.get("html_validation_status") or "")
        availability_status = str(record.get("availability_status") or "")
        availability_verified = bool(
            (availability_status == "ACTIVO" and record.get("availability_checked_at"))
            or (availability_status == "DESACTIVADO" and validation_status == "LISTING_REMOVED")
        )
        if not dry_run and listing_id:
            if (validation_status in {"OK", "LISTING_REMOVED"} and state != "PENDIENTE"
                    and not record.get("needs_rescrape") and availability_verified):
                payload = dict(record)
                payload.update({
                    "listing_id": listing_id,
                    "batch_id": batch,
                    "processing_state": "AD_REMOVED" if state == "AD_REMOVED" else "CLASSIFIED",
                    "operational_batch_incomplete": True,
                    "classified_at": str(record.get("classified_at") or datetime.now(timezone.utc).isoformat()),
                    "operational_collection_hold": True,
                    "manual_review_required": True,
                    "assignment_ready": False,
                    "exclude_from_assignment": True,
                })
                payload.pop("mongo_write_executed", None)
                payload.pop("mongo_persisted_at", None)
                payload.pop("mongo_persistence_state", None)
                outbox.enqueue("upsert", payload)
                with counts_lock:
                    final_persistable_ids.add(listing_id)
            else:
                outbox.enqueue("pending", {
                    "listing_id": listing_id, "url": str(record.get("url") or ""),
                    "batch_id": batch,
                    "last_processing_error_code": (
                        "DETAIL_NOT_VERIFIED" if validation_status != "OK"
                        else "AVAILABILITY_NOT_VERIFIED" if not availability_verified
                        else "CLASSIFICATION_MISSING"
                    ),
                })
        if classification.get("state") == "AD_REMOVED" or record.get("scrape_stage") == "ad_removed":
            if record.get("html_validation_status") == "LISTING_REMOVED" and not record.get("needs_rescrape"):
                increment_count("removed")
            else:
                increment_count("pending")
            return
        if record.get("html_validation_status") != "OK" or record.get("needs_rescrape"):
            increment_count("pending")
            return
        filter_status = str(record.get("filter_status") or "")
        if filter_status == "FUERA_DE_FILTRO":
            increment_count("outside_filter")
            return
        if filter_status != "PASA":
            increment_count("pending")
            return
        payload = dict(record)
        # Storage is separate from distribution: new records remain held
        # for review until the CRM release workflow has been validated.
        payload["operational_collection_hold"] = True
        payload["manual_review_required"] = True
        payload["mongo_write_executed"] = False
        # Keep verified local evidence in staging; compact only once inside
        # upsert_listing. Premature compaction removed html_path, which the
        # partial persistence gate requires, and discarded seller rail IDs.
        from copy import deepcopy
        store._sanitize_payload(deepcopy(payload))  # validate proposed Mongo document without altering raw staging
        store._yapo_identity_query(payload)
        increment_count("staged_candidates")
        if dry_run:
            increment_count("dry_run_candidates")

    # V13 intentionally disables API and cache adjudication, including legacy
    # UI flags. Operational search must not incur IA charges.
    use_ai = False
    config.deepseek_enabled = False
    adjudicator = None
    # The checkpoint callback runs while run_search is still active, before it
    # has produced its final summary. Keep an empty summary available so early
    # progress events cannot fail with an unbound local.
    summary: dict[str, Any] = {}
    event_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    event_dir = Path(getattr(config, "reports_dir", None) or out)
    event_dir.mkdir(parents=True, exist_ok=True)
    request_controller = ProxyRequestController(
        min_interval_seconds=float(getattr(config, "yapo_proxy_min_interval_seconds", 5.0)),
        max_in_flight=int(getattr(config, "yapo_proxy_max_in_flight", 1)),
        event_log_path=event_dir / f"yapo_proxy_events_{batch}_{event_stamp}.jsonl",
    )
    try:
        summary = run_search(
            search, config, include_existing=True, prioritize_new_with_control=False,
            balance_page_depth=False, verify_current_availability=True,
            fresh_detail_only=True, record_callback=checkpoint,
            discovery_callback=discovered_listing,
            should_stop=(lambda: stop_file is not None and stop_file.exists()),
            operational_priority=True, adjudicator=adjudicator,
            download_workers=workers,
            request_controller=request_controller,
            **({"resume_records": recovered} if resume else {}),
            **({"discovery_snapshot": recovery_snapshot} if recovery_snapshot else {}),
            **({"progress_callback": progress} if progress_callback else {}),
        )
    except Exception as exc:
        summary = {"batch_id": batch, "pagination_complete": False, "detail_processing_complete": False,
                   "operational_error_type": type(exc).__name__}
    finally:
        # The outermost operational entrypoint owns cleanup even if a parser,
        # callback, or downstream validation raises unexpectedly.
        request_controller.close_http_sessions()
    summary.setdefault("proxy_request_events_path", str(request_controller.event_log_path or ""))
    summary.setdefault("proxy_request_telemetry", request_controller.snapshot())
    summary["mode"] = "operational_dry_run" if dry_run else "operational_mongo_write"
    summary["resume_requested"] = resume
    summary["text_ia_enabled"] = use_ai
    summary["text_ia_calls"] = adjudicator.calls if adjudicator else 0
    summary["text_ia_cache_hits"] = adjudicator.cache_hits if adjudicator else 0
    summary["text_ia_errors"] = adjudicator.errors if adjudicator else 0
    summary["text_ia_prompt_tokens"] = adjudicator.prompt_tokens if adjudicator else 0
    summary["text_ia_completion_tokens"] = adjudicator.completion_tokens if adjudicator else 0
    summary["text_ia_estimated_actual_cost_usd_peak_uncached"] = round(adjudicator.estimated_actual_usd, 8) if adjudicator else 0
    summary["text_ia_cached_prompt_tokens"] = adjudicator.cached_prompt_tokens if adjudicator else 0
    summary["text_ia_cached_completion_tokens"] = adjudicator.cached_completion_tokens if adjudicator else 0
    summary["text_ia_cached_estimated_cost_usd_peak_uncached"] = round(adjudicator.cached_estimated_usd, 8) if adjudicator else 0
    summary["text_ia_budget_reserved_usd"] = round(adjudicator.reserved_usd, 4) if adjudicator else 0
    summary["text_ia_call_limit"] = adjudicator.max_calls if adjudicator else 0
    summary["text_ia_budget_limit_usd"] = adjudicator.max_budget if adjudicator else 0
    summary["resume_eligible_records"] = len(recovered)

    expected = int(summary.get("ads_discovered_unique") or 0)
    accounted = counts["staged_candidates"] + counts["removed"] + counts["outside_filter"] + counts["pending"]
    counts["unaccounted"] = max(0, expected - accounted)
    history = summary.get("publisher_history_metrics") or {}
    history_verified = not int(history.get("profiles") or 0) or history.get("status") == "read_only"
    ignored_removed_errors = lambda error: (
        str(error).startswith("listing_invalid_or_removed:")
        and str(error).endswith(":LISTING_REMOVED")
    )
    blocking_errors = [error for error in (summary.get("errors_or_blocks") or []) if not ignored_removed_errors(error)]
    if search.price_currency == "UF" and (search.price_min is not None or search.price_max is not None):
        uf_verified = bool(summary.get("uf_conversion_fresh")) and summary.get("uf_refresh_status") == "SII_OFFICIAL"
    else:
        uf_verified = True
    ready_for_persistence = bool(
        summary.get("pagination_complete") and summary.get("listing_selection_complete")
        and summary.get("search_filters_verified") and summary.get("mongo_dedup_verified")
        and summary.get("detail_processing_complete") and not summary.get("stopped_on_portal_block")
        and not blocking_errors and history_verified and uf_verified
        and not counts["pending"] and counts["unaccounted"] == 0
        and counts["final_records"] == expected
        and summary.get("records_selected_for_processing") == expected
        and accounted == expected
        and (not expected or summary.get("qa_verdict") == "PASSED_QA")
    )
    summary["persistence_gate"] = {
        "ready": ready_for_persistence,
        "expected_discovered": expected,
        "final_records": counts["final_records"],
        "accounted_records": accounted,
        "publisher_history_verified": history_verified,
        "uf_verified": uf_verified,
        "qa_verdict": summary.get("qa_verdict"),
        "blocking_error_count": len(blocking_errors),
        "reason": "complete_verified_batch" if ready_for_persistence else "incomplete_or_unverified_batch_no_writes",
    }

    # Full QA is a run-completion gate, not a reason to lose verified records.
    # Partial writes retain a review hold. No failed or unknown detail is written.
    partial_write_allowed = bool(
        summary.get("search_filters_verified") and summary.get("mongo_dedup_verified")
        and uf_verified and not summary.get("operational_error_type")
    )
    summary["persistence_gate"]["partial_write_allowed"] = partial_write_allowed
    if not ready_for_persistence:
        summary["persistence_gate"]["reason"] = (
            "incomplete_batch_verified_records_only" if partial_write_allowed
            else "incomplete_or_unverified_batch_no_writes"
        )
    outbox_snapshot = outbox.snapshot()
    if not dry_run:
        outbox.wait_until_idle(timeout=60.0)
        outbox_snapshot = outbox.snapshot()
    counts["writes"] = int(outbox_snapshot.get("mongo_saved") or 0)
    counts["classified_saved"] = int(outbox_snapshot.get("mongo_classified_saved") or 0)
    counts["inserted"] = int(outbox_snapshot.get("mongo_inserted") or 0)
    counts["matched"] = int(outbox_snapshot.get("mongo_matched") or 0)
    counts["modified"] = int(outbox_snapshot.get("mongo_modified") or 0)
    counts["sync_pending"] = int(outbox_snapshot.get("sync_pending") or 0)
    counts["write_errors"] = int(outbox_snapshot.get("technical_errors") or 0)
    summary["outbox_recovery"] = prior_outbox_recovery
    summary["mongo_outbox"] = {key: value for key, value in outbox_snapshot.items()
                               if key != "last_persistence_error_code"}
    summary["mongo_outbox"]["path"] = str(outbox_path)

    batch_completion: dict[str, Any] = {"status": "not_applicable_dry_run" if dry_run else "incomplete"}
    if (not dry_run and ready_for_persistence
            and len(final_persistable_ids) == expected
            and not outbox_snapshot.get("sync_pending_operations")):
        try:
            completion_result = store.mark_batch_complete(sorted(final_persistable_ids), batch_id=batch)
            batch_completion = {"status": "confirmed" if completion_result.get("matched_count") == expected else "mismatch",
                                "matched": int(completion_result.get("matched_count") or 0),
                                "expected": expected}
        except Exception as exc:
            batch_completion = {"status": "write_error", "error_type": type(exc).__name__,
                                "expected": expected}
    summary["batch_completion_marker"] = batch_completion

    reconciliation = {
        "status": "not_applicable_dry_run" if dry_run else "not_applicable_no_writes",
        "requested": 0, "confirmed": 0, "missing": 0,
        "acknowledged_classified": 0, "readback_confirmed": 0,
    }
    if not dry_run:
        expected_ids = set(final_persistable_ids)
        acknowledged_ids = outbox.acknowledged_listing_ids(kind="upsert")
        reconciliation["requested"] = len(expected_ids)
        reconciliation["acknowledged_classified"] = len(expected_ids & acknowledged_ids)
        try:
            readback_ids = set(store.existing_listing_ids(sorted(expected_ids))) if expected_ids else set()
            confirmed_ids = expected_ids & acknowledged_ids & readback_ids
            reconciliation["readback_confirmed"] = len(expected_ids & readback_ids)
            reconciliation["confirmed"] = len(confirmed_ids)
            reconciliation["missing"] = len(expected_ids - confirmed_ids)
            if reconciliation["missing"] == 0 and not outbox_snapshot.get("sync_pending_operations"):
                reconciliation["status"] = "confirmed"
            elif outbox_snapshot.get("mongo_connected") is False:
                reconciliation["status"] = "pending_sync"
            else:
                reconciliation["status"] = "mismatch"
        except Exception as exc:
            reconciliation["status"] = "readback_error"
            reconciliation["error_type"] = type(exc).__name__
    summary["write_reconciliation"] = reconciliation

    summary["mongo_writes"] = counts["writes"]
    summary["persistence"] = counts
    summary["persistence_errors"] = errors
    if progress_callback is not None:
        try:
            progress_callback({
                "phase": "persistence",
                "mongo_saved": counts["writes"],
                "mongo_inserted": counts["inserted"],
                "mongo_matched": counts["matched"],
                "mongo_modified": counts["modified"],
                "processed": counts["final_records"],
                "total": expected,
                "errors": len(summary.get("errors_or_blocks") or []) + counts["write_errors"],
                "stopped_by_user": bool(summary.get("stopped_by_user")),
            })
        except Exception:
            pass
    summary["checkpoint_path"] = str(journal)
    reconciliation_complete = bool(
        dry_run or (reconciliation.get("status") == "confirmed"
                    and (not ready_for_persistence or batch_completion.get("status") == "confirmed"))
    )
    summary["operational_complete"] = bool(
        ready_for_persistence and not counts["write_errors"]
        and reconciliation_complete
        and (dry_run or len(final_persistable_ids) == expected)
    )
    path = out / f"yapo_operational_{batch}_summary.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    end_stage = "stopped" if summary.get("stopped_by_user") else "finished"
    progress({"phase": "persistence", "stage": end_stage, "complete": summary["operational_complete"],
              "blocked": bool(summary.get("stopped_on_portal_block")),
              "block_reason": summary.get("portal_block_reason") or "",
              "pages": summary.get("pages_visited", 0), "found": expected,
              "mongo_saved": counts["writes"], "mongo_inserted": counts["inserted"],
              "mongo_matched": counts["matched"], "mongo_modified": counts["modified"],
              "processed": counts["final_records"], "total": expected,
              "errors": len(summary.get("errors_or_blocks") or []) + counts["write_errors"],
              "stopped_by_user": bool(summary.get("stopped_by_user")),
              "writes": counts["writes"], "inserted": counts["inserted"],
              "matched": counts["matched"],
              "pending": counts["pending"] + counts["unaccounted"],
              "outside": counts["outside_filter"], "removed": counts["removed"],
              "classes": classification_counts, "dry_run": dry_run})
    outbox.close(drain_timeout=0)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Yapo: búsqueda filtrada exhaustiva y almacenamiento en MongoDB.")
    parser.add_argument("--region", default="Región Metropolitana")
    parser.add_argument("--comuna", action="append", required=True)
    parser.add_argument("--operacion", required=True)
    parser.add_argument("--tipo", required=True)
    parser.add_argument("--moneda", choices=["UF", "CLP"])
    parser.add_argument("--precio-min")
    parser.add_argument("--precio-max")
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--batch-id", default="")
    parser.add_argument("--dry-run", action="store_true", help="Validar sin escribir en MongoDB.")
    parser.add_argument("--resume", action="store_true", help="Reusar fichas recientes del mismo lote; solo tras restablecimiento del acceso autorizado.")
    parser.add_argument("--stop-file", default="", help="Archivo local de cancelación cooperativa.")
    parser.add_argument("--dormitorios-min")
    parser.add_argument("--dormitorios-max")
    parser.add_argument("--detail-filters-json", default="{}")
    parser.add_argument("--progress-json", action="store_true")
    parser.add_argument("--use-ai", action="store_true", help="Analizar solo fichas que pasaron ambos filtros; requiere límites de llamadas y presupuesto configurados.")
    parser.add_argument("--ai-max-calls", type=int, default=None, help="Máximo explícito de llamadas IA (1–187).")
    parser.add_argument("--ai-max-budget-usd", type=float, default=None, help="Presupuesto máximo explícito de IA (0–3.74 USD).")
    parser.add_argument("--workers", type=int, choices=[1], default=DEFAULT_DOWNLOAD_WORKERS,
                        help="Descargas de fichas simultáneas; durante la validación se permite solo 1.")
    args = parser.parse_args(argv)
    search = SearchConfig(
        region=args.region, communes=tuple(args.comuna), operation=args.operacion,
        property_type=args.tipo, price_min=args.precio_min, price_max=args.precio_max,
        price_currency=args.moneda, output_dir=args.output_dir, batch_id=args.batch_id, live=True,
        bedrooms_min=args.dormitorios_min, bedrooms_max=args.dormitorios_max,
        detail_filters=json.loads(args.detail_filters_json),
    )
    if args.resume and not args.batch_id:
        parser.error("--resume requiere --batch-id del lote anterior")
    def progress(event: dict[str, Any]) -> None:
        if not args.progress_json:
            return
        clean = dict(event)
        if not clean.get("stage"):
            clean["stage"] = {
                "discovery": "discovery", "processing": "details", "selected": "details",
                "persistence": "storage", "classification": "classification",
            }.get(str(clean.get("phase") or ""), "details")
        clean.setdefault("pages", clean.get("pages_visited", 0))
        clean.setdefault("found", clean.get("properties_discovered", 0))
        clean.setdefault("done", clean.get("processed", 0))
        clean.setdefault("writes", clean.get("mongo_saved", 0))
        clean.setdefault("inserted", clean.get("mongo_inserted", 0))
        clean.setdefault("matched", clean.get("mongo_matched", 0))
        if "classification_counts" in clean and "classes" not in clean:
            clean["classes"] = clean["classification_counts"]
        print("YAPO_PROGRESS " + json.dumps(clean, ensure_ascii=False), flush=True)
    summary = run_operational_search(
        search, AppConfig(), dry_run=args.dry_run, resume=args.resume,
        stop_file=Path(args.stop_file) if args.stop_file else None,
        progress_callback=progress,
        use_ai=args.use_ai,
        ai_max_calls=args.ai_max_calls,
        ai_max_budget_usd=args.ai_max_budget_usd,
        workers=args.workers,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0 if summary.get("operational_complete") else 2


if __name__ == "__main__":
    raise SystemExit(main())
