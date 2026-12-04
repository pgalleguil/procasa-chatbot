"""Crash-safe local outbox for incremental Yapo persistence.

Events are fsynced locally before MongoDB is contacted. A queue event is
considered saved only after MongoDB acknowledges the write and the ack record
is also fsynced locally. Retrying an unacknowledged event is idempotent by the
existing portal-scoped listing identity.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from .config import AppConfig
from .mongo_store import MongoStore, compact_yapo_payload


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _safe_error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    name = getattr(exc, "code_name", None)
    return str(name or code or type(exc).__name__)[:80]


class PersistentMongoOutbox:
    """Append-only, replayable operations with MongoDB-majority acknowledgements."""

    def __init__(
        self,
        path: str | Path,
        config: AppConfig,
        *,
        enabled: bool = True,
        retry_seconds: float = 5.0,
        on_change: Callable[[dict[str, Any]], None] | None = None,
        start_worker: bool = True,
        store_factory: Callable[[AppConfig], MongoStore] | None = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.enabled = bool(enabled)
        self.retry_seconds = max(0.25, float(retry_seconds))
        self.on_change = on_change
        self.store_factory = store_factory or MongoStore
        self.lock = threading.RLock()
        self.sync_lock = threading.Lock()
        self.wake = threading.Event()
        self.stop_event = threading.Event()
        self._pending: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._event_ids: set[str] = set()
        self._saved_listing_ids: set[str] = set()
        self._discovered_ids: set[str] = set()
        self._downloaded_ids: set[str] = set()
        self._classified_ids: set[str] = set()
        self._classified_saved_ids: set[str] = set()
        self._saved_by_kind: dict[str, set[str]] = {}
        self._inserted = 0
        self._matched = 0
        self._modified = 0
        self._store: MongoStore | None = None
        self._mongo_connected: bool | None = None
        self._sync_errors = 0
        self._last_error_code = ""
        self._last_ack_at = ""
        self._load_journal()
        self.thread: threading.Thread | None = None
        if start_worker and self.enabled:
            self.thread = threading.Thread(target=self._worker, name="yapo-mongo-outbox", daemon=True)
            self.thread.start()
            self.wake.set()

    def _load_journal(self) -> None:
        if not self.path.is_file():
            return
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    # An uncommitted/truncated tail is ignored; the preceding
                    # checkpoint is independently fsynced by the runner.
                    continue
                event_id = str(row.get("event_id") or "")
                if not event_id:
                    continue
                if row.get("event") == "enqueue" and event_id not in self._event_ids:
                    self._event_ids.add(event_id)
                    self._pending[event_id] = row
                    listing_id = str(row.get("listing_id") or "")
                    kind = row.get("kind")
                    if listing_id and kind == "discovered":
                        self._discovered_ids.add(listing_id)
                    elif listing_id and kind == "progress":
                        self._downloaded_ids.add(listing_id)
                    elif listing_id and kind == "upsert":
                        self._classified_ids.add(listing_id)
                elif row.get("event") == "ack":
                    self._pending.pop(event_id, None)
                    listing_id = str(row.get("listing_id") or "")
                    if listing_id:
                        self._saved_listing_ids.add(listing_id)
                        if row.get("kind"):
                            self._saved_by_kind.setdefault(str(row["kind"]), set()).add(listing_id)
                        if row.get("kind") == "upsert":
                            self._classified_saved_ids.add(listing_id)
                    self._inserted += int(row.get("inserted") or 0)
                    self._matched += int(row.get("matched") or 0)
                    self._modified += int(row.get("modified") or 0)
                    self._last_ack_at = str(row.get("acked_at") or "")

    @staticmethod
    def _make_event_id(kind: str, batch_id: str, listing_id: str, payload: dict[str, Any]) -> str:
        stable = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        raw = f"{kind}\0{batch_id}\0{listing_id}\0{stable}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _append(self, row: dict[str, Any]) -> None:
        data = (json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str) + "\n").encode("utf-8")
        with self.path.open("ab") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

    def enqueue(self, kind: str, record: dict[str, Any], *, phase: str = "") -> bool:
        if kind not in {"discovered", "progress", "pending", "upsert"}:
            raise ValueError("Tipo de evento de persistencia no admitido.")
        payload = _jsonable(record)
        if kind == "discovered":
            keep = {
                "listing_id", "url", "canonical_url", "batch_id", "run_id", "discovered_at",
                "page_number", "source_search_url", "source_page_url", "discovery_title",
                "discovery_seller", "discovery_comuna", "discovery_commune_evidence",
            }
            payload = {key: value for key, value in payload.items() if key in keep}
        elif kind == "progress":
            keep = {
                "listing_id", "url", "canonical_url", "batch_id", "run_id", "title",
                "description", "descripcion", "description_available", "precio_uf", "precio_clp",
                "precio_raw", "price_value", "price_currency", "price", "precio_moneda_original",
                "comuna", "comuna_slug", "region", "tipo_propiedad", "property_type",
                "operacion", "operation", "direccion_exacta", "m2_construidos", "m2_totales",
                "superficie_util", "superficie_total", "dormitorios", "banos", "estacionamientos",
                "availability_status", "availability_checked_at", "availability_source",
                "availability_evidence", "html_validation_status", "html_validation_reason",
                "fetch_source", "contact_name", "contact_phone", "contact_email",
                "contact_whatsapp_url", "contact_button_available", "contact_data_available",
                "contact_phone_data_available", "contact_email_data_available",
                "contact_whatsapp_data_available", "quality_score", "quality_score_components",
                "image_urls_count", "seller_name", "seller_profile_id", "seller_profile_url",
                "publicador_visible", "company_name", "broker_brand",
            }
            payload = {key: value for key, value in payload.items() if key in keep}
        elif kind == "pending":
            keep = {"listing_id", "url", "canonical_url", "batch_id", "run_id",
                    "last_processing_error_code", "availability_status", "html_validation_status"}
            payload = {key: value for key, value in payload.items() if key in keep}
        elif kind == "upsert":
            payload = compact_yapo_payload(payload)
        listing_id = str(payload.get("listing_id") or MongoStore._listing_id_from_url(
            str(payload.get("url") or payload.get("canonical_url") or "")
        ) or "").strip()
        url = str(payload.get("url") or payload.get("canonical_url") or "").strip()
        batch_id = str(payload.get("batch_id") or payload.get("run_id") or "").strip()
        if not listing_id or not url or not batch_id:
            raise ValueError("Operación local sin identidad Yapo completa.")
        payload["listing_id"] = listing_id
        payload["url"] = url
        if phase:
            payload["_persistence_phase"] = phase
        event_id = self._make_event_id(kind, batch_id, listing_id, payload)
        with self.lock:
            if event_id in self._event_ids:
                return False
            row = {
                "event": "enqueue", "event_id": event_id, "kind": kind,
                "batch_id": batch_id, "listing_id": listing_id,
                "queued_at": datetime.now(timezone.utc).isoformat(), "payload": payload,
            }
            # Durable local evidence is written before any DB operation starts.
            self._append(row)
            self._event_ids.add(event_id)
            self._pending[event_id] = row
            if kind == "discovered":
                self._discovered_ids.add(listing_id)
            elif kind == "progress":
                self._downloaded_ids.add(listing_id)
            elif kind == "upsert":
                self._classified_ids.add(listing_id)
        self.wake.set()
        self._notify()
        return True

    def _get_store(self) -> MongoStore:
        if self._store is None:
            self._store = self.store_factory(self.config)
        return self._store

    def _ensure_connected(self, store: MongoStore) -> None:
        store.collection().database.command("ping")
        with self.lock:
            self._mongo_connected = True
            self._last_error_code = ""

    def _apply(self, store: MongoStore, row: dict[str, Any]) -> dict[str, int]:
        payload = dict(row.get("payload") or {})
        kind = str(row.get("kind") or "")
        batch_id = str(row.get("batch_id") or "")
        payload.pop("_persistence_phase", None)
        if kind == "discovered":
            result = store.register_pending_discovery(payload)
        elif kind == "progress":
            phase = str((row.get("payload") or {}).get("_persistence_phase") or "extracted")
            result = store.update_processing_checkpoint(payload, phase=phase)
        elif kind == "pending":
            result = store.mark_processing_pending(
                payload, batch_id=batch_id,
                error_code=str(payload.get("last_processing_error_code") or ""),
            )
        elif kind == "upsert":
            # Do not write a speculative success marker. It is set only after
            # the actual listing upsert has received a majority acknowledgement.
            payload.pop("mongo_write_executed", None)
            payload.pop("mongo_persisted_at", None)
            payload.pop("mongo_persistence_state", None)
            result = store.upsert_listing(payload)
        else:
            raise ValueError("Evento de persistencia local desconocido.")
        if kind in {"discovered", "upsert"}:
            store.mark_persisted(payload, batch_id=batch_id)
        return {
            "inserted": int(bool(result.get("inserted")) or result.get("upserted_id") is not None),
            "matched": int(result.get("matched_count") or 0),
            "modified": int(result.get("modified_count") or 0),
        }

    def sync_once(self, *, max_events: int = 100) -> int:
        if not self.enabled:
            return 0
        with self.sync_lock:
            store = self._get_store()
            try:
                self._ensure_connected(store)
            except Exception as exc:
                with self.lock:
                    self._mongo_connected = False
                    self._sync_errors += 1
                    self._last_error_code = _safe_error_code(exc)
                self._notify()
                return 0
            with self.lock:
                batch = list(self._pending.items())[:max(1, int(max_events))]
            processed = 0
            for event_id, row in batch:
                try:
                    write_result = self._apply(store, row)
                    ack = {
                        "event": "ack", "event_id": event_id,
                        "listing_id": row.get("listing_id"),
                        "batch_id": row.get("batch_id"),
                        "kind": row.get("kind"),
                        **write_result,
                        "acked_at": datetime.now(timezone.utc).isoformat(),
                    }
                    # A crash between Mongo ack and local ack causes an
                    # idempotent retry, never a false local success.
                    self._append(ack)
                except Exception as exc:
                    with self.lock:
                        self._mongo_connected = False
                        self._sync_errors += 1
                        self._last_error_code = _safe_error_code(exc)
                    self._notify()
                    break
                with self.lock:
                    self._pending.pop(event_id, None)
                    if row.get("listing_id"):
                        listing_id = str(row["listing_id"])
                        self._saved_listing_ids.add(listing_id)
                        self._saved_by_kind.setdefault(str(row.get("kind") or ""), set()).add(listing_id)
                        if row.get("kind") == "upsert":
                            self._classified_saved_ids.add(str(row["listing_id"]))
                    self._inserted += write_result["inserted"]
                    self._matched += write_result["matched"]
                    self._modified += write_result["modified"]
                    self._mongo_connected = True
                    self._last_error_code = ""
                    self._last_ack_at = ack["acked_at"]
                processed += 1
                self._notify()
            return processed

    def _worker(self) -> None:
        while not self.stop_event.is_set():
            self.wake.wait(self.retry_seconds)
            self.wake.clear()
            if self.stop_event.is_set():
                break
            while not self.stop_event.is_set():
                processed = self.sync_once()
                if processed == 0:
                    break
                with self.lock:
                    if not self._pending:
                        break

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            pending_ids = {str(row.get("listing_id") or "") for row in self._pending.values()}
            pending_ids.discard("")
            return {
                "mongo_connected": self._mongo_connected,
                "mongo_saved": len(self._saved_listing_ids),
                "mongo_classified_saved": len(self._classified_saved_ids),
                "mongo_inserted": self._inserted,
                "mongo_matched": self._matched,
                "mongo_modified": self._modified,
                "sync_pending": len(pending_ids),
                "sync_pending_operations": len(self._pending),
                "discovered": len(self._discovered_ids),
                "downloaded": len(self._downloaded_ids),
                "classified": len(self._classified_ids),
                "technical_errors": self._sync_errors,
                "last_persistence_error_code": self._last_error_code,
                "last_persisted_at": self._last_ack_at,
            }

    def acknowledged_listing_ids(self, *, kind: str | None = None) -> set[str]:
        with self.lock:
            if kind is None:
                return set(self._saved_listing_ids)
            return set(self._saved_by_kind.get(kind, set()))

    def wait_until_idle(self, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        self.wake.set()
        while time.monotonic() < deadline:
            with self.lock:
                if not self._pending:
                    return True
                connected = self._mongo_connected
            if connected is False:
                return False
            else:
                self.wake.set()
                time.sleep(0.05)
        with self.lock:
            return not self._pending

    def close(self, *, drain_timeout: float = 5.0) -> None:
        if self.thread is not None:
            self.wait_until_idle(drain_timeout)
        self.stop_event.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join(timeout=max(1.0, drain_timeout))
        client = getattr(self._store, "client", None) if self._store is not None else None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _notify(self) -> None:
        if self.on_change is None:
            return
        try:
            self.on_change(self.snapshot())
        except Exception:
            # The progress display is observational and cannot fail persistence.
            pass


def recover_outbox_directory(directory: str | Path, config: AppConfig,
                             *, exclude: str | Path | None = None) -> dict[str, int]:
    """Synchronize pending local queues from prior interrupted runs, without portal access."""
    root = Path(directory)
    excluded = Path(exclude).resolve() if exclude else None
    summary = {"files_seen": 0, "operations_acknowledged": 0, "publications_pending": 0,
               "technical_errors": 0}
    if not root.is_dir():
        return summary
    for path in sorted(root.glob("*.jsonl")):
        if excluded and path.resolve() == excluded:
            continue
        queue = PersistentMongoOutbox(path, config, enabled=True, start_worker=False)
        if queue.snapshot()["sync_pending_operations"]:
            summary["files_seen"] += 1
            before = queue.snapshot()["sync_pending_operations"]
            while queue.snapshot()["sync_pending_operations"]:
                done = queue.sync_once(max_events=100)
                summary["operations_acknowledged"] += done
                if not done:
                    break
            state = queue.snapshot()
            summary["publications_pending"] += int(state["sync_pending"] or 0)
            summary["technical_errors"] += int(state["technical_errors"] or 0)
            queue.close(drain_timeout=0)
            if state["sync_pending_operations"] and state["mongo_connected"] is False:
                break
    return summary
