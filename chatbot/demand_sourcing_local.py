"""Local demand, coverage and Yapo job ledger for the PROCASA property search.

This module stores public listing snapshots and demand metadata in SQLite only.
It never connects to MongoDB, CRM, chatbot or production services.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from chatbot.local_property_search import fold, number, public_text

JOB_STATES = {"PENDING", "RUNNING", "PAUSED", "COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}
REQUEST_STATES = {"ACTIVE", "PAUSED", "SATISFIED", "CANCELLED", "EXPIRED"}
CLASSIFICATIONS = {"DUEÑO_SEGURO", "DUEÑO_PROBABLE", "INCIERTO", "CORREDOR_PROBABLE", "CORREDOR_SEGURO", "AD_REMOVED"}
YAPO_HOSTS = {"yapo.cl", "www.yapo.cl"}


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def canonical_yapo_url(value: str) -> str:
    parts = urlsplit(str(value or ""))
    if (parts.scheme.lower() != "https" or (parts.hostname or "").lower() not in YAPO_HOSTS
            or parts.username or parts.password or parts.port not in (None, 443)):
        raise ValueError("URL Yapo inválida o fuera del dominio permitido")
    query = [(key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True)
             if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"}]
    return urlunsplit(("https", "www.yapo.cl", re.sub(r"/{2,}", "/", parts.path).rstrip("/"),
                       urlencode(query), ""))


@dataclass(frozen=True)
class YapoSearchContract:
    request_id: str
    region: str | None
    communes: list[str]
    operation: str
    property_types: list[str]
    minimum_price: float | None
    maximum_price: float | None
    currency: str
    bedrooms: float | None = None
    bathrooms: float | None = None
    parking: float | None = None
    minimum_surface_m2: float | None = None
    maximum_results: int = 30
    maximum_pages: int = 2
    maximum_seconds: int = 600
    scrape_job_id: str = ""
    force: bool = False
    source_filters: list[str] = field(default_factory=lambda: ["yapo"])

    def validate(self) -> None:
        if not self.request_id or len(self.request_id) > 80:
            raise ValueError("Identificador de solicitud inválido")
        if self.operation not in {"venta", "arriendo"}:
            raise ValueError("La operación debe ser venta o arriendo")
        if self.currency not in {"CLP", "UF", "UNKNOWN"}:
            raise ValueError("Moneda inválida")
        if not 1 <= int(self.maximum_results) <= 30 or not 1 <= int(self.maximum_pages) <= 2:
            raise ValueError("La extracción local está limitada a 30 anuncios y 2 páginas")
        if not 1 <= int(self.maximum_seconds) <= 1800:
            raise ValueError("El límite de tiempo debe estar entre 1 y 1800 segundos")
        if self.minimum_price is not None and self.maximum_price is not None and self.minimum_price > self.maximum_price:
            raise ValueError("El precio mínimo supera el máximo")
        if any(portal != "yapo" for portal in self.source_filters):
            raise ValueError("En esta fase solo se permite Yapo.cl")


class DemandStore:
    """Persistent SQLite store for requests, query coverage, Yapo jobs and new ads."""

    def __init__(self, path: Path, *, coverage_ttl_hours: int = 24, reverify_hours: int = 24):
        self.path = Path(path).expanduser().resolve()
        self.coverage_ttl_hours = max(1, min(int(coverage_ttl_hours), 24 * 30))
        self.reverify_hours = max(1, min(int(reverify_hours), 24 * 30))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=20, factory=_ClosingConnection)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=20000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _init_db(self):
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS demand_requests(
                    request_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('ACTIVE','PAUSED','SATISFIED','CANCELLED','EXPIRED')),
                    query_text TEXT NOT NULL, interpreted_json TEXT NOT NULL, profile_json TEXT,
                    result_limit INTEGER NOT NULL DEFAULT 5, last_search_id TEXT, result_summary_json TEXT,
                    source_mode TEXT NOT NULL DEFAULT 'all', expires_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_demand_request_active ON demand_requests(state, updated_at DESC);
                CREATE TABLE IF NOT EXISTS search_segments(
                    segment_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, portal TEXT NOT NULL,
                    scope_json TEXT NOT NULL, direct_filters_json TEXT NOT NULL, post_filters_json TEXT NOT NULL,
                    started_at TEXT NOT NULL, finished_at TEXT, expires_at TEXT,
                    state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','PAUSED','COMPLETED','PARTIAL','FAILED','CANCELLED')),
                    pages_processed INTEGER NOT NULL DEFAULT 0, pages_total INTEGER, found_count INTEGER NOT NULL DEFAULT 0,
                    new_count INTEGER NOT NULL DEFAULT 0, updated_count INTEGER NOT NULL DEFAULT 0,
                    duplicate_count INTEGER NOT NULL DEFAULT 0, removed_count INTEGER NOT NULL DEFAULT 0,
                    blocked_count INTEGER NOT NULL DEFAULT 0, error_count INTEGER NOT NULL DEFAULT 0,
                    coverage_complete INTEGER NOT NULL DEFAULT 0, detail_json TEXT NOT NULL DEFAULT '{}',
                    FOREIGN KEY(request_id) REFERENCES demand_requests(request_id)
                );
                CREATE INDEX IF NOT EXISTS idx_segment_reuse ON search_segments(portal,state,coverage_complete,finished_at);
                CREATE TABLE IF NOT EXISTS scrape_jobs(
                    job_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, request_id TEXT NOT NULL,
                    portal TEXT NOT NULL CHECK(portal='yapo'), state TEXT NOT NULL,
                    contract_json TEXT NOT NULL, checkpoint_json TEXT NOT NULL DEFAULT '{}',
                    attempt_count INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 2,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
                    error_code TEXT, error_detail TEXT, FOREIGN KEY(request_id) REFERENCES demand_requests(request_id)
                );
                CREATE INDEX IF NOT EXISTS idx_scrape_jobs_state ON scrape_jobs(state,created_at);
                CREATE TABLE IF NOT EXISTS scrape_job_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, created_at TEXT NOT NULL,
                    state TEXT NOT NULL, progress REAL, message TEXT NOT NULL, detail_json TEXT NOT NULL DEFAULT '{}',
                    FOREIGN KEY(job_id) REFERENCES scrape_jobs(job_id)
                );
                CREATE TABLE IF NOT EXISTS external_properties(
                    listing_key TEXT PRIMARY KEY, portal TEXT NOT NULL CHECK(portal='yapo'), portal_listing_id TEXT NOT NULL,
                    canonical_url TEXT NOT NULL, aliases_json TEXT NOT NULL DEFAULT '[]', payload_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL, quality_state TEXT NOT NULL, publication_state TEXT NOT NULL,
                    advertiser_classification TEXT NOT NULL DEFAULT 'INCIERTO', classification_evidence_json TEXT NOT NULL DEFAULT '[]',
                    source_request_id TEXT NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
                    last_verified_at TEXT, last_verification_status TEXT, created_job_id TEXT NOT NULL,
                    UNIQUE(portal,portal_listing_id), FOREIGN KEY(source_request_id) REFERENCES demand_requests(request_id)
                );
                CREATE INDEX IF NOT EXISTS idx_external_properties_scope ON external_properties(quality_state,publication_state);
                CREATE TABLE IF NOT EXISTS external_price_history(
                    price_event_id INTEGER PRIMARY KEY AUTOINCREMENT, listing_key TEXT NOT NULL, changed_at TEXT NOT NULL,
                    amount REAL, currency TEXT NOT NULL, amount_clp REAL, source TEXT NOT NULL,
                    FOREIGN KEY(listing_key) REFERENCES external_properties(listing_key)
                );
                CREATE TABLE IF NOT EXISTS demand_matches(
                    request_id TEXT NOT NULL, listing_key TEXT NOT NULL, matched_at TEXT NOT NULL,
                    mandatory_json TEXT NOT NULL, preferences_json TEXT NOT NULL,
                    PRIMARY KEY(request_id,listing_key),
                    FOREIGN KEY(request_id) REFERENCES demand_requests(request_id),
                    FOREIGN KEY(listing_key) REFERENCES external_properties(listing_key)
                );
                CREATE TABLE IF NOT EXISTS capture_opportunities(
                    opportunity_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, listing_key TEXT NOT NULL,
                    detected_at TEXT NOT NULL, owner_classification TEXT NOT NULL, evidence_json TEXT NOT NULL,
                    mandatory_json TEXT NOT NULL, preference_json TEXT NOT NULL, prior_management_state TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'INFORMATIONAL', UNIQUE(request_id,listing_key),
                    FOREIGN KEY(request_id) REFERENCES demand_requests(request_id),
                    FOREIGN KEY(listing_key) REFERENCES external_properties(listing_key)
                );
                CREATE TABLE IF NOT EXISTS demand_schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
                INSERT OR IGNORE INTO demand_schema_migrations VALUES(1, strftime('%Y-%m-%dT%H:%M:%fZ','now'));
            """)

    def create_request(self, request_id: str, query: str, interpreted: dict, result_limit: int = 5) -> None:
        now = utcnow()
        with self.connect() as db:
            db.execute("INSERT INTO demand_requests(request_id,created_at,updated_at,state,query_text,interpreted_json,result_limit) VALUES(?,?,?,'ACTIVE',?,?,?)",
                       (request_id, now, now, query, _json(interpreted), int(result_limit)))

    def update_request_profile(self, request_id: str, profile: dict, *, source_mode="all", result_limit=5):
        with self.connect() as db:
            changed = db.execute("UPDATE demand_requests SET updated_at=?,profile_json=?,source_mode=?,result_limit=? WHERE request_id=? AND state IN ('ACTIVE','PAUSED')",
                                 (utcnow(), _json(profile), source_mode, int(result_limit), request_id)).rowcount
            if not changed:
                raise KeyError("Solicitud no disponible para edición")

    def request(self, request_id: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM demand_requests WHERE request_id=?", (request_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["interpreted"] = json.loads(item.pop("interpreted_json"))
        item["profile"] = json.loads(item["profile_json"]) if item.get("profile_json") else None
        item["result_summary"] = json.loads(item.pop("result_summary_json")) if item.get("result_summary_json") else None
        return item

    def record_search(self, request_id: str, result: dict):
        summary = {key: result.get(key) for key in ("search_id", "compatible_count", "review_count", "elapsed_ms", "result_limit")}
        with self.connect() as db:
            db.execute("UPDATE demand_requests SET updated_at=?,last_search_id=?,result_summary_json=? WHERE request_id=?",
                       (utcnow(), result.get("search_id"), _json(summary), request_id))

    def list_requests(self, limit: int = 50):
        with self.connect() as db:
            rows = db.execute("SELECT request_id,created_at,updated_at,state,query_text,result_limit,last_search_id,result_summary_json FROM demand_requests ORDER BY updated_at DESC LIMIT ?",
                              (min(max(1, int(limit)), 200),)).fetchall()
        return [{**dict(row), "result_summary": json.loads(row["result_summary_json"]) if row["result_summary_json"] else None}
                for row in rows]

    def set_request_state(self, request_id: str, state: str):
        if state not in REQUEST_STATES:
            raise ValueError("Estado de solicitud inválido")
        with self.connect() as db:
            changed = db.execute("UPDATE demand_requests SET state=?,updated_at=? WHERE request_id=?",
                                 (state, utcnow(), request_id)).rowcount
        if not changed:
            raise KeyError("Solicitud no encontrada")

    def create_segment(self, request_id: str, scope: dict, direct: dict, post: dict,
                       *, state="PENDING", segment_id: str | None = None):
        segment_id = segment_id or hashlib.sha256((request_id + _json(scope) + utcnow()).encode()).hexdigest()[:24]
        with self.connect() as db:
            db.execute("INSERT INTO search_segments(segment_id,request_id,portal,scope_json,direct_filters_json,post_filters_json,started_at,state) VALUES(?,?,'yapo',?,?,?,?,?)",
                       (segment_id, request_id, _json(scope), _json(direct), _json(post), utcnow(), state))
        return segment_id

    def complete_segment(self, segment_id: str, *, state: str, pages: int, found: int, new: int,
                         updated: int, duplicates: int, removed: int, blocked: int, errors: int,
                         complete: bool, detail: dict | None = None):
        if state not in JOB_STATES:
            raise ValueError("Estado de cobertura inválido")
        now = datetime.now(timezone.utc)
        expiry = (now + timedelta(hours=self.coverage_ttl_hours)).isoformat() if complete and state == "COMPLETED" else None
        with self.connect() as db:
            db.execute("UPDATE search_segments SET finished_at=?,expires_at=?,state=?,pages_processed=?,found_count=?,new_count=?,updated_count=?,duplicate_count=?,removed_count=?,blocked_count=?,error_count=?,coverage_complete=?,detail_json=? WHERE segment_id=?",
                       (now.isoformat(), expiry, state, pages, found, new, updated, duplicates, removed,
                        blocked, errors, int(bool(complete and state == "COMPLETED")), _json(detail or {}), segment_id))

    def reusable_coverage(self, request_profile: dict, *, region: str | None = "Metropolitana", now=None):
        now = now or datetime.now(timezone.utc)
        cutoff = (now - timedelta(hours=self.coverage_ttl_hours)).isoformat()
        with self.connect() as db:
            rows = db.execute("SELECT * FROM search_segments WHERE portal='yapo' AND state='COMPLETED' AND coverage_complete=1 AND finished_at>=? AND expires_at>=? ORDER BY finished_at DESC",
                              (cutoff, now.isoformat())).fetchall()
        requested_op = fold(request_profile.get("operation"))
        requested_types = {fold(v) for v in request_profile.get("property_types", [])}
        requested_communes = {fold(v) for v in request_profile.get("comunas", [])}
        requested_max = number(request_profile.get("max_price_clp"))
        for row in rows:
            scope = json.loads(row["scope_json"])
            if fold(scope.get("operation")) != requested_op or fold(scope.get("region") or "") != fold(region or ""):
                continue
            covered_types = {fold(v) for v in scope.get("property_types", [])}
            if requested_types and not requested_types.issubset(covered_types):
                continue
            covered_communes = {fold(v) for v in scope.get("communes", [])}
            # Empty scope communes means the full observed region, so it covers a commune subset.
            if covered_communes and not requested_communes.issubset(covered_communes):
                continue
            if requested_max and scope.get("max_price_clp") and scope["max_price_clp"] < requested_max:
                continue
            return dict(row)
        return None

    def enqueue_job(self, request_id: str, contract: YapoSearchContract, *, idempotency_key: str,
                    max_attempts: int = 2):
        contract.validate()
        now = utcnow()
        job_id = contract.scrape_job_id or hashlib.sha256((idempotency_key + now).encode()).hexdigest()[:24]
        payload = asdict(contract)
        with self.connect() as db:
            existing = db.execute("SELECT job_id FROM scrape_jobs WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if existing:
                return existing["job_id"], False
            db.execute("INSERT INTO scrape_jobs(job_id,idempotency_key,request_id,portal,state,contract_json,max_attempts,created_at,updated_at) VALUES(?,?,?,'yapo','PENDING',?,?,?,?)",
                       (job_id, idempotency_key, request_id, _json(payload), max(1, min(int(max_attempts), 5)), now, now))
            db.execute("INSERT INTO scrape_job_events(job_id,created_at,state,progress,message) VALUES(?,?,'PENDING',0,'Esperando certificación del scraper Yapo')",
                       (job_id, now))
        return job_id, True

    def update_job(self, job_id: str, state: str, message: str, *, progress: float | None = None,
                   checkpoint: dict | None = None, error_code: str | None = None,
                   error_detail: str | None = None, counts: dict | None = None):
        if state not in JOB_STATES:
            raise ValueError("Estado de trabajo inválido")
        now = utcnow()
        with self.connect() as db:
            row = db.execute("SELECT checkpoint_json,attempt_count FROM scrape_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError("Trabajo no encontrado")
            check = json.loads(row["checkpoint_json"] or "{}")
            check.update(checkpoint or {})
            if counts:
                check["counts"] = counts
            db.execute("UPDATE scrape_jobs SET state=?,updated_at=?,started_at=CASE WHEN ?='RUNNING' THEN COALESCE(started_at,?) ELSE started_at END,finished_at=CASE WHEN ? IN ('COMPLETED','PARTIAL','FAILED','CANCELLED') THEN ? ELSE NULL END,error_code=?,error_detail=?,checkpoint_json=? WHERE job_id=?",
                       (state, now, state, now, state, now, error_code, error_detail, _json(check), job_id))
            db.execute("INSERT INTO scrape_job_events(job_id,created_at,state,progress,message,detail_json) VALUES(?,?,?,?,?,?)",
                       (job_id, now, state, progress, public_text(message)[:400], _json(counts or {})))

    def job(self, job_id: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM scrape_jobs WHERE job_id=?", (job_id,)).fetchone()
            events = db.execute("SELECT created_at,state,progress,message,detail_json FROM scrape_job_events WHERE job_id=? ORDER BY event_id", (job_id,)).fetchall()
        if not row:
            return None
        item = dict(row)
        item["contract"] = json.loads(item.pop("contract_json"))
        item["checkpoint"] = json.loads(item.pop("checkpoint_json"))
        item["events"] = [{**dict(event), "detail": json.loads(event["detail_json"])} for event in events]
        return item

    def coverage(self, limit: int = 100):
        with self.connect() as db:
            rows = db.execute("SELECT segment_id,request_id,scope_json,direct_filters_json,post_filters_json,started_at,finished_at,expires_at,state,pages_processed,pages_total,found_count,new_count,updated_count,duplicate_count,removed_count,blocked_count,error_count,coverage_complete,detail_json FROM search_segments ORDER BY started_at DESC LIMIT ?",
                              (min(max(1, int(limit)), 500),)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for source, target in (("scope_json", "scope"), ("direct_filters_json", "direct_filters"),
                                   ("post_filters_json", "post_filters"), ("detail_json", "detail")):
                item[target] = json.loads(item.pop(source) or "{}")
            result.append(item)
        return result

    def opportunities(self, limit: int = 100):
        with self.connect() as db:
            rows = db.execute("SELECT opportunity_id,request_id,listing_key,detected_at,owner_classification,evidence_json,mandatory_json,preference_json,prior_management_state,state FROM capture_opportunities ORDER BY detected_at DESC LIMIT ?",
                              (min(max(1, int(limit)), 500),)).fetchall()
        return [{**dict(row), "evidence": json.loads(row["evidence_json"]),
                 "mandatory": json.loads(row["mandatory_json"]), "preferences": json.loads(row["preference_json"])}
                for row in rows]

    def recover_interrupted_jobs(self):
        with self.connect() as db:
            rows = db.execute("SELECT job_id FROM scrape_jobs WHERE state='RUNNING'").fetchall()
        for row in rows:
            self.update_job(row["job_id"], "PARTIAL", "La aplicación se cerró; el checkpoint quedó guardado para reanudar", error_code="APP_RESTARTED")
        return len(rows)

    def external_rows(self, *, approved_only=True):
        condition = "quality_state='APPROVED' AND publication_state IN ('CURRENT','LINK_MODIFIED') AND last_verification_status IN ('CURRENT','LINK_MODIFIED')" if approved_only else "1=1"
        with self.connect() as db:
            rows = db.execute(f"SELECT payload_json FROM external_properties WHERE {condition} ORDER BY last_seen_at DESC").fetchall()
        return [json.loads(row[0]) for row in rows]

    def pending_rows_for_job(self, job_id: str):
        with self.connect() as db:
            rows = db.execute("SELECT payload_json FROM external_properties WHERE created_job_id=? AND quality_state='PENDING_VERIFICATION'",
                              (job_id,)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def ingest_snapshot(self, request_id: str, job_id: str, snapshot: dict, *, now: str | None = None):
        """Accept parser output into local pending review; never imply availability."""
        if snapshot.get("schema_version") != "yapo_local_snapshot_v1" or snapshot.get("mode") != "local_only" or snapshot.get("source_portal") != "yapo":
            raise ValueError("Se requiere el contrato de snapshot local-only del scraper Yapo existente")
        now = now or utcnow()
        counts = {key: 0 for key in ("new", "updated", "duplicates", "rejected", "identity_conflicts", "pending_verification", "price_conflicts")}
        with self.connect() as db:
            for record in snapshot.get("results", []):
                if not isinstance(record, dict):
                    counts["rejected"] += 1
                    continue
                try:
                    row, portal_id, evidence = normalize_yapo_record(record)
                except ValueError:
                    counts["rejected"] += 1
                    continue
                key = row["listing_key"]
                content_hash = hashlib.sha256(_json(row).encode()).hexdigest()
                collision = db.execute("SELECT portal_listing_id FROM external_properties WHERE portal='yapo' AND canonical_url=? AND listing_key<>?",
                                       (row["canonical_url"], key)).fetchone()
                if collision:
                    counts["identity_conflicts"] += 1
                    continue
                existing = db.execute("SELECT content_hash,aliases_json,payload_json FROM external_properties WHERE listing_key=?", (key,)).fetchone()
                aliases = set(json.loads(existing["aliases_json"])) if existing else set()
                if existing and existing["content_hash"] == content_hash:
                    counts["duplicates"] += 1
                    db.execute("UPDATE external_properties SET last_seen_at=? WHERE listing_key=?", (now, key))
                    continue
                if existing:
                    previous = json.loads(existing["payload_json"])
                    old_price = (previous.get("price_clp"), previous.get("price_uf"), previous.get("price_currency"))
                    new_price = (row.get("price_clp"), row.get("price_uf"), row.get("price_currency"))
                    if old_price != new_price:
                        db.execute("INSERT INTO external_price_history(listing_key,changed_at,amount,currency,amount_clp,source) VALUES(?,?,?,?,?,'yapo_extraction')",
                                   (key, now, row.get("price_uf") if row.get("price_currency") == "UF" else row.get("price_clp"), row.get("price_currency", "UNKNOWN"), row.get("price_clp")))
                    old_url = previous.get("canonical_url")
                    if old_url and old_url != row["canonical_url"]:
                        aliases.add(old_url)
                    counts["updated"] += 1
                else:
                    counts["new"] += 1
                    if row.get("price_currency") not in {"CLP", "UF"} or not (row.get("price_clp") or row.get("price_uf")):
                        counts["price_conflicts"] += 1
                aliases.add(row["canonical_url"])
                db.execute("INSERT INTO external_properties(listing_key,portal,portal_listing_id,canonical_url,aliases_json,payload_json,content_hash,quality_state,publication_state,advertiser_classification,classification_evidence_json,source_request_id,first_seen_at,last_seen_at,created_job_id) VALUES(?,'yapo',?,?,?,?,?,'PENDING_VERIFICATION','PENDING',?,?,?,?,?,?) ON CONFLICT(listing_key) DO UPDATE SET canonical_url=excluded.canonical_url,aliases_json=excluded.aliases_json,payload_json=excluded.payload_json,content_hash=excluded.content_hash,quality_state='PENDING_VERIFICATION',publication_state='PENDING',advertiser_classification=excluded.advertiser_classification,classification_evidence_json=excluded.classification_evidence_json,last_seen_at=excluded.last_seen_at,created_job_id=excluded.created_job_id",
                           (key, portal_id, row["canonical_url"], _json(sorted(aliases)), _json(row), content_hash,
                            row.get("classification_state", "INCIERTO"), _json(row.get("classification_evidence") or []),
                            request_id, now, now, job_id))
                if not existing and row.get("price_currency") in {"CLP", "UF"}:
                    amount = row.get("price_uf") if row.get("price_currency") == "UF" else row.get("price_clp")
                    if amount:
                        db.execute("INSERT INTO external_price_history(listing_key,changed_at,amount,currency,amount_clp,source) VALUES(?,?,?,?,?,'yapo_extraction')",
                                   (key, now, amount, row.get("price_currency"), row.get("price_clp")))
                counts["pending_verification"] += 1
        return counts

    def record_verification(self, listing_key: str, result: dict, *, prior_management_state="UNKNOWN",
                            uf_conversion: dict | None = None):
        """Promote only identity and price verified ads; removed ads remain historical."""
        checked_at = result.get("checked_at") or utcnow()
        status = result.get("status") or "PENDING"
        identity = result.get("identity_verified") is True
        price_status = result.get("price_status")
        price_ok = price_status in {"PRICE_MATCH", "PRICE_CHANGED"} and result.get("price_value") and result.get("price_currency") in {"CLP", "UF"}
        if status in {"REMOVED", "EXPIRED"}:
            quality, publication = "HISTORICAL", status
        elif status in {"CURRENT", "LINK_MODIFIED"} and identity and price_ok:
            quality, publication = "APPROVED", status
        elif status == "BLOCKED":
            quality, publication = "PENDING_VERIFICATION", "BLOCKED"
        elif status == "CONNECTION_ERROR":
            quality, publication = "PENDING_VERIFICATION", "CONNECTION_ERROR"
        else:
            quality, publication = "PENDING_VERIFICATION", "PENDING"
        with self.connect() as db:
            row = db.execute("SELECT payload_json,advertiser_classification,classification_evidence_json,source_request_id FROM external_properties WHERE listing_key=?", (listing_key,)).fetchone()
            if not row:
                raise KeyError("Propiedad externa no encontrada")
            payload = json.loads(row["payload_json"])
            if price_ok:
                currency = result["price_currency"]
                amount = float(result["price_value"])
                payload.update(price_currency=currency, price_valid=True, last_price_verified_at=checked_at,
                               price_clp=int(amount) if currency == "CLP" else None,
                               price_uf=amount if currency == "UF" else None,
                               price_conversion_uf_clp=None, price_conversion_date=None)
                if currency == "UF" and isinstance(uf_conversion, dict):
                    rate, date = number(uf_conversion.get("rate")), uf_conversion.get("date")
                    if rate and date:
                        payload.update(price_clp=int(round(amount * rate)), price_conversion_uf_clp=rate,
                                       price_conversion_date=str(date))
            if identity:
                final_url = result.get("final_url") or payload["canonical_url"]
                aliases = set(json.loads(db.execute("SELECT aliases_json FROM external_properties WHERE listing_key=?", (listing_key,)).fetchone()[0]))
                if payload.get("canonical_url"):
                    aliases.add(payload["canonical_url"])
                aliases.add(final_url)
                db.execute("UPDATE external_properties SET aliases_json=? WHERE listing_key=?", (_json(sorted(aliases)), listing_key))
                payload["canonical_url"] = final_url
                payload["photos"] = result.get("photos") or payload.get("photos", [])
                payload["published"] = status in {"CURRENT", "LINK_MODIFIED"}
                payload["operational_state"] = "ACTIVE" if payload["published"] else status
                if payload["published"]:
                    payload["last_availability_verified_at"] = checked_at
            db.execute("UPDATE external_properties SET payload_json=?,content_hash=?,quality_state=?,publication_state=?,last_verified_at=?,last_verification_status=?,canonical_url=? WHERE listing_key=?",
                       (_json(payload), hashlib.sha256(_json(payload).encode()).hexdigest(), quality, publication,
                        checked_at, status, payload.get("canonical_url"), listing_key))
            if price_ok:
                db.execute("INSERT INTO external_price_history(listing_key,changed_at,amount,currency,amount_clp,source) VALUES(?,?,?,?,?,'live_verification')",
                           (listing_key, checked_at, float(result["price_value"]), result["price_currency"], payload.get("price_clp")))
        if quality == "APPROVED":
            self.match_active_requests(listing_key, prior_management_state=prior_management_state)
        return {"listing_key": listing_key, "quality_state": quality, "publication_state": publication,
                "identity_verified": identity, "price_verified": bool(price_ok), "last_verified_at": checked_at}

    def match_active_requests(self, listing_key: str, *, prior_management_state="UNKNOWN"):
        with self.connect() as db:
            prop_row = db.execute("SELECT payload_json,advertiser_classification,classification_evidence_json FROM external_properties WHERE listing_key=? AND quality_state='APPROVED' AND publication_state IN ('CURRENT','LINK_MODIFIED')", (listing_key,)).fetchone()
            requests = db.execute("SELECT request_id,profile_json FROM demand_requests WHERE state='ACTIVE' AND profile_json IS NOT NULL").fetchall()
        if not prop_row:
            return 0
        prop = json.loads(prop_row["payload_json"])
        classification = prop_row["advertiser_classification"]
        evidence = json.loads(prop_row["classification_evidence_json"] or '[]')
        matched = 0
        for request in requests:
            profile = json.loads(request["profile_json"])
            mandatory, preferences = evaluate_requirements(prop, profile)
            if not mandatory["passed"]:
                continue
            now = utcnow()
            with self.connect() as db:
                db.execute("INSERT OR IGNORE INTO demand_matches VALUES(?,?,?,?,?)",
                           (request["request_id"], listing_key, now, _json(mandatory), _json(preferences)))
                is_owner = classification in {"DUEÑO_SEGURO", "DUEÑO_PROBABLE"}
                if is_owner and evidence:
                    opportunity_id = hashlib.sha256((request["request_id"] + listing_key).encode()).hexdigest()[:24]
                    db.execute("INSERT OR IGNORE INTO capture_opportunities VALUES(?,?,?,?,?,?,?,?,?,'INFORMATIONAL')",
                               (opportunity_id, request["request_id"], listing_key, now, classification,
                                _json(evidence), _json(mandatory), _json(preferences), prior_management_state))
            matched += 1
        return matched

    def stats(self):
        with self.connect() as db:
            def count(sql): return db.execute(sql).fetchone()[0]
            by_state = {row[0]: row[1] for row in db.execute("SELECT state,COUNT(*) FROM demand_requests GROUP BY state")}
            job_states = {row[0]: row[1] for row in db.execute("SELECT state,COUNT(*) FROM scrape_jobs GROUP BY state")}
            properties = {row[0]: row[1] for row in db.execute("SELECT quality_state,COUNT(*) FROM external_properties GROUP BY quality_state")}
            return {"requests": count("SELECT COUNT(*) FROM demand_requests"), "requests_by_state": by_state,
                    "jobs": job_states, "external_properties": properties,
                    "matches": count("SELECT COUNT(*) FROM demand_matches"),
                    "opportunities": count("SELECT COUNT(*) FROM capture_opportunities"),
                    "complete_coverage": count("SELECT COUNT(*) FROM search_segments WHERE coverage_complete=1")}


def normalize_yapo_record(record: dict):
    listing_id = str(record.get("listing_id") or "")
    url = canonical_yapo_url(record.get("canonical_url") or record.get("url") or "")
    match = re.search(r"/([0-9]{5,})/?$", urlsplit(url).path)
    if not listing_id.isdigit() or not match or match.group(1) != listing_id:
        raise ValueError("Identidad de publicación no coincide con URL")
    if record.get("html_validation_status") != "OK" or record.get("scrape_stage") != "parsed":
        raise ValueError("El scraper no validó la página de detalle")
    operation = {"venta": "VENTA", "arriendo": "ARRIENDO", "arriendo_temporada": "ARRIENDO"}.get(fold(record.get("operacion")))
    kind_map = {"casa": "CASA", "departamento": "DEPARTAMENTO", "sitio": "TERRENO", "parcela": "PARCELA",
                "oficina": "OFICINA", "local/bodega": "LOCAL/OFICINA", "estacionamiento": "ESTACIONAMIENTO"}
    kind = kind_map.get(fold(record.get("tipo_propiedad")))
    if not operation or not kind:
        raise ValueError("Operación o tipo de propiedad no identificados")
    title = public_text(record.get("title"))[:300]
    description = public_text(record.get("description"))[:4000]
    price = number(record.get("precio_original_num"))
    currency = fold(record.get("precio_moneda_original")).upper()
    currency = "UF" if currency == "CLF" else currency
    valid_price = bool(price and currency in {"CLP", "UF"} and str(record.get("precio_raw") or record.get("price") or "").strip())
    attrs = {}
    for source, target in (("dormitorios", "bedrooms"), ("banos", "bathrooms"), ("estacionamientos", "parking"),
                           ("m2_construidos", "usable_surface_m2"), ("m2_totales", "total_surface_m2")):
        value = number(record.get(source))
        if value is not None:
            attrs[target] = value
    photos = []
    for item in record.get("image_urls") or []:
        try:
            photo = urlsplit(str(item))
        except ValueError:
            continue
        if photo.scheme == "https" and photo.hostname and not photo.username and not photo.password and str(item) not in photos:
            photos.append(str(item).split("#", 1)[0])
        if len(photos) >= 6: break
    classification_obj = record.get("classification") if isinstance(record.get("classification"), dict) else {}
    raw_value = str(record.get("classification_state") or classification_obj.get("state") or "INCIERTO")
    classification_by_fold = {fold(value).upper(): value for value in CLASSIFICATIONS}
    raw_classification = classification_by_fold.get(fold(raw_value).upper(), "INCIERTO")
    evidence_values = record.get("classification_evidence") or classification_obj.get("evidence") or []
    if isinstance(evidence_values, str): evidence_values = [evidence_values]
    evidence_values = [public_text(value)[:300] for value in evidence_values if public_text(value)][:20]
    if raw_classification not in CLASSIFICATIONS or raw_classification in {"DUEÑO_SEGURO", "DUEÑO_PROBABLE"} and not evidence_values:
        raw_classification, evidence_values = "INCIERTO", []
    advertiser = ({"DUEÑO_SEGURO": "private_owner", "DUEÑO_PROBABLE": "private_owner",
                   "CORREDOR_PROBABLE": "broker", "CORREDOR_SEGURO": "broker"}.get(raw_classification, "uncertain"))
    row = {"listing_key": f"external:yapo:{listing_id}", "property_code": listing_id,
           "source_type": "EXTERNAL", "source_portal": "yapo", "operation": operation,
           "property_type": kind, "commune": public_text(record.get("comuna"))[:100],
           "region": public_text(record.get("region"))[:100], "sector": "", "title": title,
           "description": description, "canonical_url": url, "price_clp": int(price) if valid_price and currency == "CLP" else None,
           "price_uf": float(price) if valid_price and currency == "UF" else None,
           "price_currency": currency if valid_price else "UNKNOWN", "price_valid": False,
           "published": None, "operational_state": "PENDING_VERIFICATION", "attributes": attrs,
           "features": {}, "photos": photos, "classification_state": raw_classification,
           "advertiser_type": advertiser, "classification_evidence": evidence_values,
           "source_updated_at": record.get("processed_at"), "last_availability_verified_at": None,
           "last_price_verified_at": None}
    evidence = {"scraper_status": record.get("html_validation_status"),
                "scraper_evidence": public_text(record.get("html_validation_evidence"))[:500],
                "scraper_version": record.get("scraper_version"), "currency_parsed": currency if valid_price else None,
                "advertiser_classification": raw_classification, "classification_evidence": evidence_values}
    return row, listing_id, evidence


def evaluate_requirements(row: dict, profile: dict):
    failures = []
    if fold(row.get("operation")) != fold(profile.get("operation")): failures.append("OPERATION")
    if profile.get("comunas") and fold(row.get("commune")) not in {fold(x) for x in profile["comunas"]}: failures.append("COMMUNE")
    if profile.get("property_types") and fold(row.get("property_type")) not in {fold(x) for x in profile["property_types"]}: failures.append("TYPE")
    from chatbot.local_property_search import normalized_price_clp
    from chatbot.local_property_search import price_in_profile_range
    within, price_reason = price_in_profile_range(row, profile)
    if within is False or within is None: failures.append(price_reason or "PRICE_UNKNOWN")
    for key, minimum in (profile.get("minimum_attributes") or {}).items():
        actual = number((row.get("attributes") or {}).get(key))
        if actual is None: failures.append("UNKNOWN_" + key.upper())
        elif actual < minimum: failures.append("MINIMUM_" + key.upper())
    preference_matches = []
    for feature in profile.get("required_features", []):
        value = (row.get("features") or {}).get(feature)
        if value is not True: failures.append("FEATURE_" + fold(feature).upper())
    return ({"passed": not failures, "failures": failures}, {"matched": preference_matches})


class YapoScraperAdapter:
    """Adapter for the repository's existing bounded --local-only Yapo CLI."""

    def __init__(self, script_path: Path, *, certification_path: Path, python: str | None = None):
        self.script_path = Path(script_path).resolve()
        self.certification_path = Path(certification_path).resolve()
        self.python = python or sys.executable

    def certification(self) -> dict:
        try:
            result = json.loads(self.certification_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"certified": False, "reason": "Falta evidencia de certificación del scraper"}
        checks = (result.get("pagination_complete") is True and result.get("filters_verified") is True
                  and result.get("deduplication_reliable") is True and result.get("removed_ads_excluded") is True
                  and int(result.get("detail_errors", 1)) == 0 and int(result.get("owner_audit_sample", 0)) > 0
                  and float(result.get("owner_precision", 0)) >= 0.95)
        return {**result, "certified": bool(result.get("state") == "CERTIFIED" and checks),
                **({} if checks and result.get("state") == "CERTIFIED" else {"reason": "No se cumplen todos los controles de certificación"})}

    def plan(self, contract: YapoSearchContract) -> dict:
        contract.validate()
        # Exact routes observed in DISCOVERY_SEED_URLS. Do not synthesize query parameters.
        region_ok = fold(contract.region) in {"metropolitana", "region metropolitana", "region metropolitana de santiago"}
        if not region_ok:
            return {"seed_url": None, "seed_urls": [], "direct_filters": {}, "post_filters": {},
                    "supported": False, "reason": "Solo existe una ruta observada para Región Metropolitana."}
        from scraper_yapo.scraping_yapo_proxys_yapo import DISCOVERY_SEED_URLS
        selected: list[str] = []
        types = {fold(v) for v in contract.property_types}
        for seed in DISCOVERY_SEED_URLS:
            path = urlsplit(seed).path.casefold()
            if contract.operation == "venta" and "venta-de-propiedades" in path and ("casa" in " ".join(types) or "departamento" in " ".join(types)):
                selected.append(seed)
            elif contract.operation == "arriendo" and "alquiler-casas" in path and any("casa" in value for value in types):
                selected.append(seed)
            elif contract.operation == "arriendo" and "alquiler-apartamentos" in path and any("departamento" in value for value in types):
                selected.append(seed)
        direct = {"operation": bool(selected), "property_type": False,
                  "region": bool(selected)}
        return {"seed_url": selected[0] if selected else None, "seed_urls": selected, "direct_filters": direct,
                "post_filters": {"communes": True, "price": True, "currency": True,
                                 "bedrooms": True, "bathrooms": True, "parking": True,
                                 "surface": True, "advertiser_classification": True},
                "limits": {"maximum_pages": contract.maximum_pages, "maximum_results": contract.maximum_results,
                           "maximum_seconds": contract.maximum_seconds},
                "supported": bool(selected), "region_filter_note": "La ruta existente consulta la Región Metropolitana completa."}

    def run(self, contract: YapoSearchContract, output_path: Path, *, cancel_event=None) -> dict:
        plan = self.plan(contract)
        certification = self.certification()
        if not plan["supported"]:
            raise RuntimeError("La categoría solicitada aún no tiene un route Yapo observado y compatible")
        if not certification.get("certified"):
            raise RuntimeError("YAPO_SCRAPER_NOT_CERTIFIED: " + certification.get("reason", "pendiente"))
        output_path = Path(output_path).resolve()
        if output_path.exists():
            raise FileExistsError("El scraper local no sobrescribe snapshots")
        started = time.monotonic()
        snapshots, logs = [], []
        seeds = plan.get("seed_urls") or [plan["seed_url"]]
        per_seed = max(1, contract.maximum_results // len(seeds))
        remaining_time = contract.maximum_seconds
        for index, seed in enumerate(seeds):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("YAPO_JOB_CANCELLED")
            target = output_path.with_name(f"{output_path.stem}_{index + 1}.json")
            log_path = target.with_suffix(".log")
            log_path.parent.mkdir(parents=True, exist_ok=True)
            command = [self.python, str(self.script_path), "--base-url", seed, "--discover",
                       "--local-only", "--no-mongo", "--max-pages", str(contract.maximum_pages),
                       "--max-urls", str(per_seed), "--target-new", str(per_seed),
                       "--local-output", str(target)]
            with log_path.open("x", encoding="utf-8") as log:
                process = subprocess.Popen(command, cwd=self.script_path.parents[1], stdout=log,
                                           stderr=subprocess.STDOUT, text=True)
                deadline = time.monotonic() + remaining_time
                while process.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        process.terminate()
                        try: process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                        raise RuntimeError("YAPO_JOB_CANCELLED")
                    if time.monotonic() >= deadline:
                        process.terminate()
                        try: process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                        raise TimeoutError("El scraper Yapo superó el límite de tiempo de la solicitud")
                    time.sleep(.2)
            if process.returncode != 0 or not target.is_file():
                raise RuntimeError(f"Scraper Yapo local-only falló en ruta {index + 1}; revisar log local {log_path.name}")
            snapshots.append(json.loads(target.read_text(encoding="utf-8")))
            logs.append(str(log_path))
            remaining_time = max(1, contract.maximum_seconds - int(time.monotonic() - started))
        records, seen = [], set()
        for snap in snapshots:
            for record in snap.get("results", []):
                identity = str(record.get("listing_id") or record.get("url") or "")
                if identity and identity not in seen:
                    seen.add(identity)
                    records.append(record)
        combined = {"schema_version": "yapo_local_snapshot_v1", "generated_at": utcnow(),
                    "source_portal": "yapo", "mode": "local_only",
                    "request_scope": {"seed_count": len(seeds), "max_pages_per_seed": contract.maximum_pages,
                                      "max_urls": contract.maximum_results, "mongodb_access": "none",
                                      "pagination_complete": None, "filters_verified": None},
                    "results": records}
        with output_path.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(combined, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        return {"output_path": str(output_path), "elapsed_seconds": round(time.monotonic() - started, 2),
                "log_paths": logs, "plan": plan}
