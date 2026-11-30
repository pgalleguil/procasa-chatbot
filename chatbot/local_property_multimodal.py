"""Local, provenance-bound storage and retrieval helpers for property imagery.

This module never fetches media or calls an external model. A caller must supply
bytes and an explicitly configured local provider. Binary images are not stored.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import uuid
from typing import Any, Mapping, Protocol, Sequence


SCHEMA_VERSION = 1
VISION_PROMPT_VERSION = "procasa-visual-evidence-es-v1"
VISION_SCHEMA_VERSION = "procasa-image-analysis-v1"
VISUAL_EMBEDDING_SCHEMA_VERSION = "procasa-visual-embedding-v1"
MAX_DESCRIPTION_CHARS = 1200
MAX_TAGS = 30
MAX_IMAGES_PER_PROPERTY = 500
SPACE_TYPES = {
    "cocina", "living", "comedor", "dormitorio", "bano", "terraza", "balcon",
    "patio", "jardin", "fachada", "estacionamiento", "areas_comunes", "vista_exterior",
    "plano", "indeterminado",
}
FEATURE_KEYS = {
    "cocina_abierta", "cocina_independiente", "isla_cocina", "ventanales_amplios",
    "iluminacion_natural_aparente", "piso_apariencia_madera", "piscina_visible",
    "jardin_visible", "patio_visible", "balcon_visible", "terraza_visible",
    "vista_mar", "vista_playa", "vista_areas_verdes",
    "vista_edificios", "vista_montanas", "vista_despejada_aparente",
    "terminaciones_modernas_aparentes", "terminaciones_antiguas_aparentes",
    "espacio_trabajo_visible",
}
FEATURE_ALIASES = {
    "vista al mar/playa": {"vista_mar", "vista_playa"},
    "vista al mar": {"vista_mar"},
    "vista a la playa": {"vista_playa"},
    "vista a areas verdes": {"vista_areas_verdes"},
    "vista a parques": {"vista_areas_verdes"},
    "vista a la cordillera": {"vista_montanas"},
    "vista a montanas": {"vista_montanas"},
    "vista despejada": {"vista_despejada_aparente"},
    "cocina americana": {"cocina_abierta"}, "cocina abierta": {"cocina_abierta"},
    "cocina integrada": {"cocina_abierta"},
    "cocina independiente": {"cocina_independiente"}, "cocina cerrada": {"cocina_independiente"},
    "isla de cocina": {"isla_cocina"}, "isla en la cocina": {"isla_cocina"},
    "ventanales": {"ventanales_amplios"}, "ventanales grandes": {"ventanales_amplios"},
    "ventanales amplios": {"ventanales_amplios"},
    "iluminacion natural": {"iluminacion_natural_aparente"},
    "luz natural": {"iluminacion_natural_aparente"},
    "piso de madera": {"piso_apariencia_madera"},
    "piscina": {"piscina_visible"},
    "jardin": {"jardin_visible"}, "patio": {"patio_visible"},
    "balcon": {"balcon_visible"},
    "terraza": {"terraza_visible"},
    "espacio de trabajo": {"espacio_trabajo_visible"},
    "home office": {"espacio_trabajo_visible"},
    "terminaciones modernas": {"terminaciones_modernas_aparentes"},
    "terminaciones antiguas": {"terminaciones_antiguas_aparentes"},
}
SENSITIVE_IMAGE_TEXT = re.compile(
    r"\b(?:persona|personas|rostro|cara identificable|nombre completo|patente|matricula|"
    r"número de teléfono|correo electrónico|email|rut|dni)\b|(?:\+?\d[\d .()-]{8,}\d)|[^\s@]+@[^\s@]+",
    re.IGNORECASE,
)
IMAGE_TEXT_FIELDS = (
    "visible_elements", "objective_description", "apparent_condition", "lighting",
    "apparent_style", "materials", "architectural_elements", "exterior_features",
    "uncertainties", "cannot_determine",
)
ANALYSIS_FIELDS = set(IMAGE_TEXT_FIELDS) | {"space_type", "observable_features", "view_type", "evidence"}

VISION_PROMPT_ES = """Analiza exclusivamente la fotografía proporcionada. Describe características inmobiliarias visibles sin utilizar conocimientos externos sobre la propiedad. No uses la ficha comercial como evidencia. Separa hechos observables de interpretaciones aparentes. Si observas agua, no afirmes que es el mar cuando no puedas distinguirlo razonablemente. Si observas una playa, indica si hay elementos visibles que respalden que la perspectiva proviene del inmueble o si podría ser una foto del entorno. No inventes características fuera del encuadre. No infieras coordenadas, direcciones, dimensiones, antigüedad, orientación, calidad estructural, precio, situación legal, disponibilidad comercial ni si se vende amoblada. No identifiques ni describas personas, rostros, patentes o datos personales. Usa null o indeterminado cuando la evidencia sea insuficiente. Devuelve exclusivamente JSON conforme al esquema recibido."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def image_analysis_cache_key(image_sha256: str, model_revision: str,
                             prompt_version: str = VISION_PROMPT_VERSION,
                             schema_version: str = VISION_SCHEMA_VERSION) -> str:
    values = [image_sha256.lower(), model_revision, prompt_version, schema_version]
    if not re.fullmatch(r"[a-f0-9]{64}", values[0]) or not model_revision.strip():
        raise ValueError("image hash and model revision are required")
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def visual_embedding_cache_key(image_sha256: str, namespace: str) -> str:
    if not re.fullmatch(r"[a-fA-F0-9]{64}", str(image_sha256)) or not namespace.strip():
        raise ValueError("image hash and encoder namespace are required")
    return hashlib.sha256(f"{image_sha256.lower()}\0{namespace}".encode()).hexdigest()


def validate_visual_analysis(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a strict, objective, personal-data-free analysis response."""
    if not isinstance(payload, Mapping) or set(payload) != ANALYSIS_FIELDS:
        raise ValueError("visual analysis must contain exactly the defined schema fields")
    result: dict[str, Any] = {}
    for field in IMAGE_TEXT_FIELDS:
        value = payload[field]
        if field in {"visible_elements", "materials", "architectural_elements", "exterior_features",
                     "uncertainties", "cannot_determine"}:
            if not isinstance(value, list) or len(value) > MAX_TAGS:
                raise ValueError(f"{field} must be a bounded list")
            clean = []
            for item in value:
                if not isinstance(item, str) or len(item) > 180 or SENSITIVE_IMAGE_TEXT.search(item):
                    raise ValueError(f"unsafe or invalid text in {field}")
                item = " ".join(item.split())
                if item and item.casefold() not in {v.casefold() for v in clean}:
                    clean.append(item)
            result[field] = clean
        else:
            if value is not None and (not isinstance(value, str) or len(value) > MAX_DESCRIPTION_CHARS
                                      or SENSITIVE_IMAGE_TEXT.search(value)):
                raise ValueError(f"unsafe or invalid text in {field}")
            result[field] = " ".join(value.split()) if isinstance(value, str) and value.strip() else None
    space_type = payload["space_type"]
    if space_type not in SPACE_TYPES:
        raise ValueError("unknown space_type")
    result["space_type"] = space_type
    view_type = payload["view_type"]
    if view_type not in {None, "mar", "playa", "agua_indeterminada", "areas_verdes",
                         "edificios", "montanas", "despejada_aparente", "otra", "indeterminada"}:
        raise ValueError("unknown view_type")
    result["view_type"] = view_type
    features = payload["observable_features"]
    if not isinstance(features, list) or len(features) > MAX_TAGS:
        raise ValueError("observable_features must be a bounded list")
    clean_features = []
    for feature in features:
        if not isinstance(feature, Mapping) or set(feature) != {"feature_key", "value", "observation", "evidence"}:
            raise ValueError("invalid observable feature schema")
        key = feature["feature_key"]
        value = feature["value"]
        if key not in FEATURE_KEYS or value not in {True, False, "indeterminate"}:
            raise ValueError("unknown feature or value")
        observation = feature["observation"]
        evidence = feature["evidence"]
        if (not isinstance(observation, str) or len(observation) > 240 or SENSITIVE_IMAGE_TEXT.search(observation)
                or not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 320
                or SENSITIVE_IMAGE_TEXT.search(evidence)):
            raise ValueError("visual feature requires safe observable evidence")
        clean_features.append({"feature_key": key, "value": value,
                               "observation": " ".join(observation.split()),
                               "evidence": " ".join(evidence.split())})
    result["observable_features"] = clean_features
    evidence = payload["evidence"]
    if not isinstance(evidence, list) or len(evidence) > MAX_TAGS:
        raise ValueError("evidence must be a bounded list")
    clean_evidence = []
    for item in evidence:
        if (not isinstance(item, Mapping) or set(item) != {"feature_key", "observation"}
                or item["feature_key"] not in FEATURE_KEYS
                or not isinstance(item["observation"], str) or len(item["observation"]) > 320
                or SENSITIVE_IMAGE_TEXT.search(item["observation"])):
            raise ValueError("invalid evidence item")
        clean_evidence.append({"feature_key": item["feature_key"],
                               "observation": " ".join(item["observation"].split())})
    result["evidence"] = clean_evidence
    return result


class LocalVisionProvider(Protocol):
    """Local-only adapter. Implementations must not make network requests."""

    model_revision: str

    def analyze_image(self, image_bytes: bytes, *, prompt: str, schema: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def encode_image(self, image_bytes: bytes) -> Sequence[float]: ...

    def encode_text(self, text: str) -> Sequence[float]: ...


@dataclass(frozen=True)
class MediaLimits:
    max_properties_per_batch: int = 20
    max_properties_per_day: int = 50
    max_requests_per_run: int = 250
    max_concurrency_per_host: int = 1
    minimum_host_delay_seconds: float = 2.0
    max_image_downloads_per_property: int = 30
    max_image_bytes: int = 10 * 1024 * 1024
    max_batch_bytes: int = 250 * 1024 * 1024
    max_retries: int = 2

    def __post_init__(self):
        if (not 1 <= self.max_properties_per_batch <= 20
                or not 1 <= self.max_properties_per_day <= 50
                or not 1 <= self.max_requests_per_run <= 250 or self.max_concurrency_per_host != 1
                or self.minimum_host_delay_seconds < 2
                or not 1 <= self.max_image_downloads_per_property <= 30
                or not 1 <= self.max_image_bytes <= 10 * 1024 * 1024
                or not 1 <= self.max_batch_bytes <= 250 * 1024 * 1024
                or not 0 <= self.max_retries <= 2):
            raise ValueError("media safety limits may be lowered, but not raised without approval")


class LocalPropertyMediaStore:
    """Additive SQLite media tables; property/catalog rows are never replaced."""

    def __init__(self, catalog_path: str | Path):
        self.path = Path(catalog_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def initialize(self):
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS procasa_media_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS procasa_media_snapshots(
                    snapshot_id TEXT PRIMARY KEY, property_code TEXT NOT NULL,
                    property_identity TEXT NOT NULL, page_url TEXT, final_url TEXT,
                    page_sha256 TEXT, status TEXT NOT NULL, gallery_completeness TEXT NOT NULL,
                    image_count INTEGER NOT NULL DEFAULT 0, captured_at TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}');
                CREATE INDEX IF NOT EXISTS idx_procasa_media_snapshot_code_time
                    ON procasa_media_snapshots(property_code,captured_at DESC);
                CREATE TABLE IF NOT EXISTS procasa_image_assets(
                    image_sha256 TEXT PRIMARY KEY,mime_type TEXT,width INTEGER,height INTEGER,
                    size_bytes INTEGER,validation_status TEXT NOT NULL,first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS procasa_property_images(
                    image_id TEXT PRIMARY KEY,property_code TEXT NOT NULL,property_identity TEXT NOT NULL,
                    gallery_id TEXT NOT NULL,position INTEGER NOT NULL,original_url TEXT NOT NULL,
                    normalized_url TEXT NOT NULL,final_url TEXT,source TEXT NOT NULL,
                    source_attribute TEXT,http_status INTEGER,validation_status TEXT NOT NULL,
                    image_sha256 TEXT REFERENCES procasa_image_assets(image_sha256),mime_type TEXT,
                    width INTEGER,height INTEGER,size_bytes INTEGER,local_ref TEXT,
                    analysis_status TEXT NOT NULL DEFAULT 'PENDING',is_current INTEGER NOT NULL DEFAULT 1,
                    first_seen_at TEXT NOT NULL,last_seen_at TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_procasa_image_current_url
                    ON procasa_property_images(property_code,normalized_url,gallery_id) WHERE is_current=1;
                CREATE INDEX IF NOT EXISTS idx_procasa_image_current_property
                    ON procasa_property_images(property_code,is_current,position);
                CREATE INDEX IF NOT EXISTS idx_procasa_image_hash
                    ON procasa_property_images(image_sha256);
                CREATE TABLE IF NOT EXISTS procasa_image_history(
                    change_id INTEGER PRIMARY KEY AUTOINCREMENT,image_id TEXT NOT NULL,
                    changed_at TEXT NOT NULL,change_kind TEXT NOT NULL,before_json TEXT,after_json TEXT);
                CREATE TABLE IF NOT EXISTS procasa_image_analysis_cache(
                    cache_key TEXT PRIMARY KEY,image_sha256 TEXT NOT NULL,model_revision TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,schema_version TEXT NOT NULL,analysis_json TEXT NOT NULL,
                    created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS procasa_image_evidence(
                    evidence_id TEXT PRIMARY KEY,property_code TEXT NOT NULL,listing_key TEXT,
                    property_identity TEXT NOT NULL,image_id TEXT NOT NULL,image_sha256 TEXT NOT NULL,
                    feature_key TEXT NOT NULL,value_json TEXT NOT NULL,observation TEXT NOT NULL,
                    evidence_text TEXT NOT NULL,provenance TEXT NOT NULL,model_revision TEXT,
                    prompt_version TEXT,schema_version TEXT,analysis_cache_key TEXT,
                    review_status TEXT NOT NULL,created_at TEXT NOT NULL,reviewed_at TEXT,
                    FOREIGN KEY(image_id) REFERENCES procasa_property_images(image_id));
                CREATE INDEX IF NOT EXISTS idx_procasa_image_evidence_scope
                    ON procasa_image_evidence(property_code,listing_key,feature_key,review_status);
                CREATE TABLE IF NOT EXISTS procasa_image_embeddings(
                    image_sha256 TEXT NOT NULL,namespace TEXT NOT NULL,dimension INTEGER NOT NULL,
                    vector BLOB NOT NULL,created_at TEXT NOT NULL,
                    PRIMARY KEY(image_sha256,namespace));
                CREATE TABLE IF NOT EXISTS procasa_media_jobs(
                    job_id TEXT PRIMARY KEY,property_code TEXT NOT NULL,status TEXT NOT NULL,
                    created_at TEXT NOT NULL,updated_at TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,
                    checkpoint_json TEXT NOT NULL DEFAULT '{}',result_json TEXT NOT NULL DEFAULT '{}',
                    error_code TEXT);
                CREATE TABLE IF NOT EXISTS procasa_media_daily_usage(
                    usage_date TEXT PRIMARY KEY,property_jobs INTEGER NOT NULL DEFAULT 0,
                    request_budget_units INTEGER NOT NULL DEFAULT 0,downloaded_bytes INTEGER NOT NULL DEFAULT 0);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_procasa_media_job_active
                    ON procasa_media_jobs(property_code) WHERE status IN ('PENDING','RUNNING','PAUSED');
                CREATE INDEX IF NOT EXISTS idx_procasa_media_job_status
                    ON procasa_media_jobs(status,created_at);
                CREATE TABLE IF NOT EXISTS procasa_image_evidence_reviews(
                    review_id TEXT PRIMARY KEY,evidence_id TEXT NOT NULL,decision TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL,previous_status TEXT NOT NULL,
                    FOREIGN KEY(evidence_id) REFERENCES procasa_image_evidence(evidence_id));
            """)
            db.execute("INSERT OR IGNORE INTO procasa_media_meta(key,value) VALUES('schema_version',?)",
                       (str(SCHEMA_VERSION),))
            db.commit()

    @staticmethod
    def _code(value: Any) -> str:
        code = str(value or "").strip()
        if not re.fullmatch(r"[0-9]{3,12}", code):
            raise ValueError("invalid PROCASA property code")
        return code

    @staticmethod
    def _normalize_url(value: str) -> str:
        from urllib.parse import urlsplit, urlunsplit
        parsed = urlsplit(value.strip())
        if (parsed.scheme.casefold() != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.port not in (None, 443)):
            raise ValueError("unsafe image URL")
        return urlunsplit(("https", parsed.hostname.casefold(), parsed.path or "/", parsed.query, ""))

    def enqueue_refresh(self, property_code: Any) -> dict[str, Any]:
        code = self._code(property_code)
        now, job_id = utcnow(), uuid.uuid4().hex
        with self.connect() as db:
            row = db.execute("SELECT job_id,status FROM procasa_media_jobs WHERE property_code=? "
                             "AND status IN ('PENDING','RUNNING','PAUSED')", (code,)).fetchone()
            if row:
                return {"job_id": row[0], "status": row[1], "deduplicated": True}
            day = now[:10]
            usage = db.execute("SELECT property_jobs FROM procasa_media_daily_usage WHERE usage_date=?", (day,)).fetchone()
            if usage and int(usage[0]) >= 50:
                raise RuntimeError("daily media property limit reached")
            db.execute("INSERT INTO procasa_media_jobs(job_id,property_code,status,created_at,updated_at) "
                       "VALUES(?,?,'PENDING',?,?)", (job_id, code, now, now))
            db.execute("INSERT INTO procasa_media_daily_usage(usage_date,property_jobs) VALUES(?,1) "
                       "ON CONFLICT(usage_date) DO UPDATE SET property_jobs=property_jobs+1", (day,))
        return {"job_id": job_id, "status": "PENDING", "deduplicated": False}

    def reserve_request_budget(self, units: int = 1, *, daily_limit: int = 250) -> None:
        """Conservative local guard; callers may count a policy check as a unit."""
        if not 1 <= units <= 2 or not 1 <= daily_limit <= 250:
            raise ValueError("invalid daily media request budget")
        day = utcnow()[:10]
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO procasa_media_daily_usage(usage_date) VALUES(?)", (day,))
            used = db.execute("SELECT request_budget_units FROM procasa_media_daily_usage WHERE usage_date=?",
                              (day,)).fetchone()[0]
            if int(used) + units > daily_limit:
                raise RuntimeError("daily media request limit reached")
            db.execute("UPDATE procasa_media_daily_usage SET request_budget_units=request_budget_units+? WHERE usage_date=?",
                       (units, day))

    def record_downloaded_bytes(self, count: int, *, daily_limit: int = 250 * 1024 * 1024) -> None:
        if not 0 <= count <= daily_limit or not 1 <= daily_limit <= 250 * 1024 * 1024:
            raise ValueError("invalid media byte budget")
        day = utcnow()[:10]
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO procasa_media_daily_usage(usage_date) VALUES(?)", (day,))
            used = db.execute("SELECT downloaded_bytes FROM procasa_media_daily_usage WHERE usage_date=?",
                              (day,)).fetchone()[0]
            if int(used) + count > daily_limit:
                raise RuntimeError("daily media download byte limit reached")
            db.execute("UPDATE procasa_media_daily_usage SET downloaded_bytes=downloaded_bytes+? WHERE usage_date=?",
                       (count, day))

    def media_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT job_id,property_code,status,created_at,updated_at,attempts,checkpoint_json,result_json,error_code "
                             "FROM procasa_media_jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            return None
        return {"job_id": row[0], "property_code": row[1], "status": row[2],
                "created_at": row[3], "updated_at": row[4], "attempts": row[5],
                "checkpoint": json.loads(row[6]), "result": json.loads(row[7]), "error_code": row[8]}

    def recover_interrupted_jobs(self, *, max_attempts: int = 2) -> dict[str, int]:
        if not 1 <= max_attempts <= 2:
            raise ValueError("max_attempts must be 1..2")
        now = utcnow()
        with self.connect() as db:
            resumed = db.execute("UPDATE procasa_media_jobs SET status='PENDING',updated_at=? "
                                 "WHERE status='RUNNING' AND attempts<?", (now, max_attempts)).rowcount
            partial = db.execute("UPDATE procasa_media_jobs SET status='PARTIAL',updated_at=?,error_code='RESTART_RETRY_LIMIT' "
                                 "WHERE status='RUNNING' AND attempts>=?", (now, max_attempts)).rowcount
            return {"resumed": resumed, "partial": partial}

    def pending_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        if not 1 <= limit <= 20:
            raise ValueError("media recovery queue limit must be 1..20")
        with self.connect() as db:
            rows = db.execute("SELECT job_id,property_code,status,attempts,checkpoint_json "
                              "FROM procasa_media_jobs WHERE status='PENDING' ORDER BY created_at LIMIT ?",
                              (limit,)).fetchall()
        return [{"job_id": row[0], "property_code": row[1], "status": row[2],
                 "attempts": row[3], "checkpoint": json.loads(row[4])} for row in rows]

    def update_job(self, job_id: str, *, status: str, checkpoint: Mapping[str, Any] | None = None,
                   result: Mapping[str, Any] | None = None, error_code: str | None = None) -> dict[str, Any]:
        allowed = {"PENDING", "RUNNING", "PAUSED", "COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}
        if status not in allowed:
            raise ValueError("invalid media job status")
        now = utcnow()
        with self.connect() as db:
            previous = db.execute("SELECT status,attempts FROM procasa_media_jobs WHERE job_id=?",
                                  (job_id,)).fetchone()
            if not previous:
                raise KeyError("media job not found")
            attempts = int(previous[1]) + int(status == "RUNNING" and previous[0] != "RUNNING")
            cursor = db.execute("UPDATE procasa_media_jobs SET status=?,updated_at=?,checkpoint_json=?,result_json=?,error_code=?,attempts=? WHERE job_id=?",
                                (status, now, json.dumps(checkpoint or {}, ensure_ascii=False),
                                 json.dumps(result or {}, ensure_ascii=False), error_code, attempts, job_id))
            if cursor.rowcount != 1:
                raise KeyError("media job not found")
            row = db.execute("SELECT job_id,property_code,status,created_at,updated_at,attempts,checkpoint_json,result_json,error_code "
                             "FROM procasa_media_jobs WHERE job_id=?", (job_id,)).fetchone()
        return {"job_id": row[0], "property_code": row[1], "status": row[2],
                "created_at": row[3], "updated_at": row[4], "attempts": row[5],
                "checkpoint": json.loads(row[6]), "result": json.loads(row[7]), "error_code": row[8]}

    def record_gallery(self, property_code: Any, *, page_url: str, final_url: str | None,
                       status: str, gallery_completeness: str = "UNKNOWN",
                       gallery_images: Sequence[Mapping[str, Any]] = (), page_sha256: str | None = None,
                       captured_at: str | None = None, details: Mapping[str, Any] | None = None) -> dict[str, Any]:
        code = self._code(property_code)
        from owner_portal.property_media import _property_url_matches, _valid_image_url
        if not _property_url_matches(page_url, code) or (final_url and not _property_url_matches(final_url, code)):
            raise ValueError("property page identity does not match the requested code")
        if status not in {"COMPLETE", "PARTIAL", "EMPTY", "BLOCKED", "ERROR", "IDENTITY_MISMATCH", "PENDING"}:
            raise ValueError("invalid gallery status")
        if gallery_completeness not in {"COMPLETE", "PARTIAL", "UNKNOWN"}:
            raise ValueError("invalid gallery completeness")
        if len(gallery_images) > MAX_IMAGES_PER_PROPERTY:
            raise ValueError("gallery reference limit exceeded")
        now = captured_at or utcnow()
        snapshot_id = uuid.uuid4().hex
        normalized_images = []
        for position, raw in enumerate(gallery_images):
            url = str(raw.get("url") or "").strip()
            if not _valid_image_url(url):
                raise ValueError("gallery contains an untrusted image host")
            final_image_url = str(raw.get("final_url") or "").strip() or None
            if final_image_url and not _valid_image_url(final_image_url):
                raise ValueError("gallery image redirect is outside the trusted image hosts")
            identity = str(raw.get("property_identity") or f"procasa:{code}")
            if identity != f"procasa:{code}" or raw.get("property_code_match", True) is not True:
                raise ValueError("gallery image identity mismatch")
            gallery_id = str(raw.get("gallery_id") or "").strip()
            source_attribute = str(raw.get("source_attribute") or "unknown")[:80]
            if not gallery_id:
                raise ValueError("gallery image has no gallery provenance")
            normalized_url = self._normalize_url(url)
            normalized_images.append({**dict(raw), "url": url, "final_url": final_image_url,
                                      "normalized_url": normalized_url,
                                      "position": int(raw.get("position", position)),
                                      "gallery_id": gallery_id, "source_attribute": source_attribute})
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO procasa_media_snapshots(snapshot_id,property_code,property_identity,page_url,final_url,page_sha256,status,gallery_completeness,image_count,captured_at,details_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (snapshot_id, code, f"procasa:{code}", page_url, final_url, page_sha256, status,
                        gallery_completeness, len(normalized_images), now,
                        json.dumps(details or {}, ensure_ascii=False, sort_keys=True)))
            seen_keys = set()
            inserted = updated = unchanged = 0
            for image in normalized_images:
                key = (image["normalized_url"], image["gallery_id"])
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                row = db.execute("SELECT image_id,image_sha256,validation_status,position,is_current,analysis_status "
                                 "FROM procasa_property_images WHERE property_code=? AND normalized_url=? AND gallery_id=? "
                                 "ORDER BY is_current DESC LIMIT 1", (code, *key)).fetchone()
                image_id = row[0] if row else hashlib.sha256(f"{code}\0{key[0]}\0{key[1]}".encode()).hexdigest()
                image_sha = image.get("image_sha256")
                if image_sha is not None and not re.fullmatch(r"[a-fA-F0-9]{64}", str(image_sha)):
                    raise ValueError("invalid image SHA-256")
                state = str(image.get("validation_status") or ("CONTENT_VALIDATED" if image_sha else "REFERENCE_ONLY"))
                allowed_states = {"REFERENCE_ONLY", "FETCH_PENDING", "CONTENT_VALIDATED", "INVALID", "BLOCKED", "ERROR"}
                if state not in allowed_states:
                    raise ValueError("invalid image validation state")
                after = {"url": image["url"], "final_url": image.get("final_url"),
                         "image_sha256": image_sha, "position": image["position"],
                         "validation_status": state, "mime_type": image.get("mime_type"),
                         "width": image.get("width"), "height": image.get("height"),
                         "size_bytes": image.get("size_bytes"), "http_status": image.get("http_status")}
                if row and row[1] == image_sha and row[2] == state and int(row[3]) == image["position"] and row[4] == 1:
                    unchanged += 1
                else:
                    if image_sha:
                        db.execute("INSERT INTO procasa_image_assets(image_sha256,mime_type,width,height,size_bytes,validation_status,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?,?) "
                                   "ON CONFLICT(image_sha256) DO UPDATE SET last_seen_at=excluded.last_seen_at,validation_status=excluded.validation_status",
                                   (image_sha, image.get("mime_type"), image.get("width"), image.get("height"),
                                    image.get("size_bytes"), "CONTENT_VALIDATED", now, now))
                    if row:
                        before = {"image_sha256": row[1], "validation_status": row[2], "position": row[3], "is_current": row[4]}
                        db.execute("INSERT INTO procasa_image_history(image_id,changed_at,change_kind,before_json,after_json) VALUES(?,?,?,?,?)",
                                   (image_id, now, "IMAGE_REFERENCE_UPDATED", json.dumps(before), json.dumps(after, ensure_ascii=False)))
                        analysis_status = row[5] if row[1] == image_sha else "PENDING"
                        db.execute("UPDATE procasa_property_images SET position=?,original_url=?,final_url=?,source=?,source_attribute=?,http_status=?,validation_status=?,image_sha256=?,mime_type=?,width=?,height=?,size_bytes=?,local_ref=?,analysis_status=?,is_current=1,last_seen_at=? WHERE image_id=?",
                                   (image["position"], image["url"], image.get("final_url"), str(image.get("source") or "PROCASA_PUBLIC_PROPERTY"),
                                    image["source_attribute"], image.get("http_status"), state, image_sha,
                                    image.get("mime_type"), image.get("width"), image.get("height"), image.get("size_bytes"),
                                    image.get("local_ref"), analysis_status, now, image_id))
                        updated += 1
                    else:
                        db.execute("INSERT INTO procasa_property_images(image_id,property_code,property_identity,gallery_id,position,original_url,normalized_url,final_url,source,source_attribute,http_status,validation_status,image_sha256,mime_type,width,height,size_bytes,local_ref,analysis_status,is_current,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                                   (image_id, code, f"procasa:{code}", image["gallery_id"], image["position"], image["url"],
                                    image["normalized_url"], image.get("final_url"), str(image.get("source") or "PROCASA_PUBLIC_PROPERTY"),
                                    image["source_attribute"], image.get("http_status"), state, image_sha,
                                    image.get("mime_type"), image.get("width"), image.get("height"), image.get("size_bytes"),
                                    image.get("local_ref"), "PENDING", now, now))
                        db.execute("INSERT INTO procasa_image_history(image_id,changed_at,change_kind,after_json) VALUES(?,?,?,?)",
                                   (image_id, now, "IMAGE_REFERENCE_ADDED", json.dumps(after, ensure_ascii=False)))
                        inserted += 1
            # Only an explicitly complete response may retire references. A
            # blocked, partial, or structurally unknown page preserves prior media.
            if status in {"COMPLETE", "EMPTY"} and gallery_completeness == "COMPLETE":
                rows = db.execute("SELECT image_id,normalized_url,gallery_id FROM procasa_property_images "
                                  "WHERE property_code=? AND is_current=1", (code,)).fetchall()
                for old in rows:
                    if (old[1], old[2]) not in seen_keys:
                        db.execute("UPDATE procasa_property_images SET is_current=0,last_seen_at=? WHERE image_id=?",
                                   (now, old[0]))
                        db.execute("INSERT INTO procasa_image_history(image_id,changed_at,change_kind,before_json) VALUES(?,?,?,?)",
                                   (old[0], now, "IMAGE_REFERENCE_RETIRED", json.dumps({"is_current": True})))
            db.commit()
        return {"snapshot_id": snapshot_id, "property_code": code, "status": status,
                "gallery_completeness": gallery_completeness, "image_count": len(seen_keys),
                "new_images": inserted, "updated_images": updated, "unchanged_images": unchanged}

    def analyze_image(self, image_id: str, image_bytes: bytes, provider: LocalVisionProvider,
                      *, listing_key: str | None = None) -> dict[str, Any]:
        if not image_bytes or len(image_bytes) > 10 * 1024 * 1024:
            raise ValueError("image payload outside configured size limit")
        try:
            from PIL import Image
            import io
            with Image.open(io.BytesIO(image_bytes)) as image:
                image.verify()
                mime = Image.MIME.get(image.format or "")
                width, height = image.size
        except Exception as exc:
            raise ValueError("corrupt or unsupported image") from exc
        if not mime or width <= 0 or height <= 0 or width * height > 100_000_000:
            raise ValueError("invalid image content")
        digest = hashlib.sha256(image_bytes).hexdigest()
        revision = str(getattr(provider, "model_revision", "")).strip()
        if not revision:
            raise ValueError("vision provider must identify its immutable local model revision")
        cache_key = image_analysis_cache_key(digest, revision)
        with self.connect() as db:
            row = db.execute("SELECT i.property_code,i.property_identity,i.image_sha256,i.is_current,a.validation_status,i.mime_type "
                             "FROM procasa_property_images i LEFT JOIN procasa_image_assets a USING(image_sha256) "
                             "WHERE i.image_id=?", (image_id,)).fetchone()
            if not row or row[2] != digest or row[3] != 1 or row[4] != "CONTENT_VALIDATED":
                raise ValueError("image identity/hash is stale or not part of the current catalog")
            if row[5] and row[5].casefold() != mime.casefold():
                raise ValueError("image MIME type changed since catalog validation")
            if listing_key is not None and listing_key not in {
                    f"procasa:{row[0]}:venta", f"procasa:{row[0]}:arriendo"}:
                raise ValueError("operation identity does not belong to the photographed property")
            cached = db.execute("SELECT analysis_json FROM procasa_image_analysis_cache WHERE cache_key=?",
                                (cache_key,)).fetchone()
            if cached:
                result = json.loads(cached[0])
            else:
                raw = provider.analyze_image(image_bytes, prompt=VISION_PROMPT_ES,
                                              schema={"fields": sorted(ANALYSIS_FIELDS),
                                                      "space_types": sorted(SPACE_TYPES),
                                                      "feature_keys": sorted(FEATURE_KEYS)})
                result = validate_visual_analysis(raw)
                db.execute("INSERT INTO procasa_image_analysis_cache(cache_key,image_sha256,model_revision,prompt_version,schema_version,analysis_json,created_at) VALUES(?,?,?,?,?,?,?)",
                           (cache_key, digest, revision, VISION_PROMPT_VERSION,
                            VISION_SCHEMA_VERSION, json.dumps(result, ensure_ascii=False, sort_keys=True), utcnow()))
            description = result.get("objective_description") or ""
            evidence_items = [{"feature_key": "__caption__", "value": None,
                               "observation": description, "evidence": "Automatic image description"}]
            evidence_items.extend(result["observable_features"])
            for item in evidence_items:
                feature_key = item["feature_key"]
                value_json = json.dumps(item["value"], ensure_ascii=False)
                evidence_id = hashlib.sha256(f"{image_id}\0{digest}\0{feature_key}\0{cache_key}\0{listing_key or ''}".encode()).hexdigest()
                existing = db.execute("SELECT evidence_id FROM procasa_image_evidence WHERE evidence_id=?",
                                      (evidence_id,)).fetchone()
                if existing:
                    continue
                db.execute("INSERT INTO procasa_image_evidence(evidence_id,property_code,listing_key,property_identity,image_id,image_sha256,feature_key,value_json,observation,evidence_text,provenance,model_revision,prompt_version,schema_version,analysis_cache_key,review_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'AUTOMATIC',?)",
                           (evidence_id, row[0], listing_key, row[1], image_id, digest, feature_key,
                            value_json, item.get("observation") or "", item.get("evidence") or "",
                            "LOCAL_VISION_MODEL", revision, VISION_PROMPT_VERSION,
                            VISION_SCHEMA_VERSION, cache_key, utcnow()))
            db.execute("UPDATE procasa_property_images SET analysis_status='AUTOMATIC',last_seen_at=? WHERE image_id=?",
                       (utcnow(), image_id))
            db.commit()
        return {"image_id": image_id, "image_sha256": digest, "cache_hit": bool(cached),
                "model_revision": revision, "analysis": result}

    def cache_visual_embedding(self, image_id: str, image_bytes: bytes,
                               provider: LocalVisionProvider, namespace: str) -> dict[str, Any]:
        """Persist one normalized image vector in its own immutable namespace."""
        import numpy as np
        if not namespace.strip() or not image_bytes or len(image_bytes) > 10 * 1024 * 1024:
            raise ValueError("invalid visual embedding input")
        digest = hashlib.sha256(image_bytes).hexdigest()
        with self.connect() as db:
            row = db.execute("SELECT image_sha256,is_current,validation_status FROM procasa_property_images WHERE image_id=?",
                             (image_id,)).fetchone()
            if not row or row[0] != digest or row[1] != 1 or row[2] != "CONTENT_VALIDATED":
                raise ValueError("image identity/hash is stale or not validated")
            existing = db.execute("SELECT dimension FROM procasa_image_embeddings WHERE image_sha256=? AND namespace=?",
                                  (digest, namespace)).fetchone()
            if existing:
                return {"image_sha256": digest, "namespace": namespace,
                        "dimension": existing[0], "cache_hit": True}
            vector = np.asarray(provider.encode_image(image_bytes), dtype="<f4")
            if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all():
                raise ValueError("invalid visual image vector")
            norm = float(np.linalg.norm(vector))
            if not math.isfinite(norm) or norm <= 0:
                raise ValueError("visual image vector has zero norm")
            vector = vector / norm
            db.execute("INSERT INTO procasa_image_embeddings(image_sha256,namespace,dimension,vector,created_at) VALUES(?,?,?,?,?)",
                       (digest, namespace, int(vector.size), vector.tobytes(), utcnow()))
        return {"image_sha256": digest, "namespace": namespace,
                "dimension": int(vector.size), "cache_hit": False}

    def review_evidence(self, evidence_id: str, decision: str) -> dict[str, Any]:
        states = {"confirm": "CONFIRMED", "reject": "REJECTED", "indeterminate": "INDETERMINATE"}
        if decision not in states:
            raise ValueError("decision must be confirm, reject, or indeterminate")
        now = utcnow()
        with self.connect() as db:
            row = db.execute("SELECT e.evidence_id,e.feature_key,e.review_status,e.image_id,e.image_sha256, "
                             "i.image_sha256,i.is_current FROM procasa_image_evidence e "
                             "JOIN procasa_property_images i USING(image_id) WHERE e.evidence_id=?",
                             (evidence_id,)).fetchone()
            if not row or row[1] == "__caption__":
                raise KeyError("reviewable feature evidence not found")
            if row[4] != row[5] or row[6] != 1:
                raise ValueError("evidence refers to a stale or changed photograph")
            if row[2] in {"CONFIRMED", "REJECTED", "INDETERMINATE"}:
                raise ValueError("evidence already has a human decision; create a new analysis after changes")
            db.execute("INSERT INTO procasa_image_evidence_reviews(review_id,evidence_id,decision,reviewed_at,previous_status) VALUES(?,?,?,?,?)",
                       (uuid.uuid4().hex, evidence_id, decision, now, row[2]))
            db.execute("UPDATE procasa_image_evidence SET review_status=?,reviewed_at=? WHERE evidence_id=?",
                       (states[decision], now, evidence_id))
        return {"evidence_id": evidence_id, "feature_key": row[1],
                "review_status": states[decision], "reviewed_at": now,
                "image_sha256": row[4]}

    def property_media(self, property_code: Any, *, listing_key: str | None = None) -> dict[str, Any]:
        code = self._code(property_code)
        with self.connect() as db:
            latest = db.execute("SELECT status,gallery_completeness,captured_at,image_count FROM procasa_media_snapshots "
                                "WHERE property_code=? ORDER BY captured_at DESC LIMIT 1", (code,)).fetchone()
            images = db.execute("SELECT image_id,position,original_url,final_url,source,source_attribute,http_status,validation_status,image_sha256,mime_type,width,height,size_bytes,analysis_status "
                                "FROM procasa_property_images WHERE property_code=? AND is_current=1 "
                                "ORDER BY position,image_id", (code,)).fetchall()
            evidence = db.execute("SELECT e.evidence_id,e.listing_key,e.image_id,e.image_sha256,e.feature_key,e.value_json,e.observation,e.evidence_text,e.provenance,e.review_status,e.model_revision,e.prompt_version,e.schema_version,i.image_sha256,i.is_current "
                                  "FROM procasa_image_evidence e JOIN procasa_property_images i USING(image_id) "
                                  "WHERE e.property_code=? AND i.is_current=1 AND e.image_sha256=i.image_sha256 "
                                  "AND (e.listing_key IS NULL OR e.listing_key=? OR e.listing_key=?) "
                                  "ORDER BY e.created_at,e.evidence_id", (code, listing_key or "", f"procasa:{code}")).fetchall()
        clean_images, seen = [], set()
        for row in images:
            identity = ("sha", row[8]) if row[8] else ("url", row[2])
            if identity in seen:
                continue
            seen.add(identity)
            clean_images.append({"image_id": row[0], "position": row[1], "url": row[3] or row[2],
                                 "source": row[4], "source_attribute": row[5],
                                 "http_status": row[6], "validation_status": row[7],
                                 "image_sha256": row[8], "mime_type": row[9], "width": row[10],
                                 "height": row[11], "size_bytes": row[12], "analysis_status": row[13]})
        clean_evidence = []
        for row in evidence:
            if row[13] != row[3] or row[14] != 1:
                continue
            if row[1] and listing_key and row[1] not in {listing_key, f"procasa:{code}"}:
                continue
            clean_evidence.append({"evidence_id": row[0], "listing_key": row[1], "image_id": row[2],
                                   "image_sha256": row[3], "feature_key": row[4],
                                   "value": json.loads(row[5]), "observation": row[6],
                                   "evidence": row[7], "provenance": row[8],
                                   "review_status": row[9], "model_revision": row[10],
                                   "prompt_version": row[11], "schema_version": row[12],
                                   "current": True, "current_sha256": row[13]})
        captions = []
        for item in clean_evidence:
            if item["feature_key"] == "__caption__" and item["observation"]:
                caption = {"text": item["observation"], "image_id": item["image_id"],
                           "image_sha256": item["image_sha256"], "current": True,
                           "current_sha256": item["image_sha256"], "property_code": code,
                           "property_identity": f"procasa:{code}", "review_status": item["review_status"]}
                if caption not in captions:
                    captions.append(caption)
        return {"property_code": code, "property_identity": f"procasa:{code}",
                "gallery_status": latest[0] if latest else "NOT_FETCHED",
                "gallery_completeness": latest[1] if latest else "UNKNOWN",
                "gallery_checked_at": latest[2] if latest else None,
                "gallery_reference_count": latest[3] if latest else 0,
                "images": clean_images, "image_captions": captions,
                "image_evidence": [item for item in clean_evidence if item["feature_key"] != "__caption__"]}

    def stats(self) -> dict[str, Any]:
        with self.connect() as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "procasa_property_images" not in tables:
                return {"configured": False}
            images = dict(db.execute("SELECT validation_status,COUNT(*) FROM procasa_property_images "
                                     "WHERE is_current=1 GROUP BY validation_status"))
            jobs = dict(db.execute("SELECT status,COUNT(*) FROM procasa_media_jobs GROUP BY status"))
            return {"configured": True,
                    "properties_with_media": db.execute("SELECT COUNT(DISTINCT property_code) FROM procasa_property_images WHERE is_current=1").fetchone()[0],
                    "current_image_references": db.execute("SELECT COUNT(*) FROM procasa_property_images WHERE is_current=1").fetchone()[0],
                    "unique_image_assets": db.execute("SELECT COUNT(*) FROM procasa_image_assets").fetchone()[0],
                    "automatic_evidence": db.execute("SELECT COUNT(*) FROM procasa_image_evidence WHERE review_status='AUTOMATIC'").fetchone()[0],
                    "human_confirmed_evidence": db.execute("SELECT COUNT(*) FROM procasa_image_evidence WHERE review_status='CONFIRMED'").fetchone()[0],
                    "image_states": images, "jobs": jobs,
                    "visual_embedding_rows": db.execute("SELECT COUNT(*) FROM procasa_image_embeddings").fetchone()[0],
                    "analysis_cache_rows": db.execute("SELECT COUNT(*) FROM procasa_image_analysis_cache").fetchone()[0],
                    "daily_usage": {row[0]: {"property_jobs": row[1], "request_budget_units": row[2],
                                             "downloaded_bytes": row[3]}
                                    for row in db.execute("SELECT usage_date,property_jobs,request_budget_units,downloaded_bytes "
                                                          "FROM procasa_media_daily_usage ORDER BY usage_date DESC LIMIT 7")},
                    "vision_provider": "NOT_CONFIGURED"}


class SQLiteVisualRetriever:
    """Text-to-image retrieval in one encoder namespace, aggregated per image hash."""

    def __init__(self, store: LocalPropertyMediaStore, provider: LocalVisionProvider,
                 namespace: str, *, top_images_per_property: int = 3):
        if not namespace.strip() or not 1 <= top_images_per_property <= 5:
            raise ValueError("invalid visual retrieval configuration")
        self.store, self.provider, self.namespace = store, provider, namespace
        self.top_images_per_property = top_images_per_property

    def rank(self, query: str, rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        if not query.strip() or not rows:
            return {}
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("numpy is required for visual similarity") from exc
        query_vector = np.asarray(self.provider.encode_text(query), dtype=np.float32)
        if query_vector.ndim != 1 or not np.isfinite(query_vector).all() or np.linalg.norm(query_vector) == 0:
            raise ValueError("invalid visual text vector")
        query_vector = query_vector / np.linalg.norm(query_vector)
        properties: dict[str, str] = {}
        for row in rows:
            code = str(row.get("property_code") or "")
            key = str(row.get("listing_key") or "")
            identity = str(row.get("listing_identity") or "")
            operation = str(row.get("operation") or "").upper()
            if (str(row.get("source_type") or "").casefold() == "procasa"
                    and code.isdigit() and operation in {"VENTA", "ARRIENDO"}
                    and identity == f"procasa:{code}:{operation}" and key):
                properties[key] = code
        if not properties:
            return {}
        hashes = sorted(set(properties.values()))
        scores: dict[str, list[tuple[float, str]]] = {key: [] for key in properties}
        placeholders = ",".join("?" for _ in hashes)
        with self.store.connect() as db:
            data = db.execute(f"SELECT i.property_code,MIN(i.image_id),i.image_sha256,e.dimension,e.vector "
                              f"FROM procasa_property_images i JOIN procasa_image_embeddings e USING(image_sha256) "
                              f"WHERE i.is_current=1 AND i.image_sha256 IS NOT NULL AND i.property_code IN ({placeholders}) "
                              "AND e.namespace=? GROUP BY i.property_code,i.image_sha256,e.dimension,e.vector",
                              (*hashes, self.namespace)).fetchall()
        for code, image_id, image_hash, dimension, blob in data:
            vector = np.frombuffer(blob, dtype="<f4").copy()
            if dimension != vector.size or vector.size != query_vector.size or not np.isfinite(vector).all():
                continue
            norm = np.linalg.norm(vector)
            if not norm:
                continue
            score = float(np.dot(query_vector, vector / norm))
            for key, row_code in properties.items():
                if row_code == code:
                    scores[key].append((score, image_id))
        result = {}
        for key, values in scores.items():
            # Dedup by content hash at write time; only the best three distinct
            # images contribute, so repeated aliases cannot multiply a property.
            if not values:
                continue
            values.sort(key=lambda item: (-item[0], item[1]))
            selected = values[:self.top_images_per_property]
            result[key] = {"score": sum(x[0] for x in selected) / len(selected),
                           "image_ids": [x[1] for x in selected]}
        return result


def evaluate_rankings(rankings: Mapping[str, Sequence[str]],
                      relevance: Mapping[str, Mapping[str, int]], *, k_values=(5, 10, 20)) -> dict[str, Any]:
    """Compute retrieval metrics only for queries with explicit human labels."""
    query_ids = sorted(set(rankings) & set(relevance))
    if not query_ids:
        raise ValueError("no queries have both a ranking and human relevance judgments")
    if any(not relevance[q] or any(label not in (0, 1, 2, 3) for label in relevance[q].values())
           for q in query_ids):
        raise ValueError("each evaluated query needs valid human labels in 0..3")
    totals = {f"precision_at_{k}": 0.0 for k in k_values}
    totals.update({f"recall_at_{k}": 0.0 for k in k_values})
    totals.update({f"ndcg_at_{k}": 0.0 for k in k_values})
    reciprocal, no_results, false_positives = [], 0, 0
    false_negatives_at_10 = false_negatives_at_20 = 0
    labeled_candidates = covered_labeled_candidates = 0
    for query_id in query_ids:
        ranked = list(dict.fromkeys(rankings[query_id]))
        labels = relevance[query_id]
        no_results += not ranked
        labeled_candidates += len(labels)
        false_positives += sum(1 for key in ranked if key in labels and labels[key] == 0)
        covered_labeled_candidates += sum(key in labels for key in ranked)
        relevant = {key for key, grade in labels.items() if grade > 0}
        first = next((i for i, key in enumerate(ranked, 1) if labels.get(key, 0) > 0), None)
        reciprocal.append(1 / first if first else 0.0)
        false_negatives_at_10 += sum(key not in set(ranked[:10]) for key in relevant)
        false_negatives_at_20 += sum(key not in set(ranked[:20]) for key in relevant)
        for k in k_values:
            head = ranked[:k]
            totals[f"precision_at_{k}"] += sum(labels.get(key, 0) > 0 for key in head) / max(1, k)
            totals[f"recall_at_{k}"] += sum(key in relevant for key in head) / max(1, len(relevant))
            gains = [labels.get(key, 0) for key in head]
            dcg = sum((2**grade - 1) / math.log2(i + 2) for i, grade in enumerate(gains))
            ideal = sorted(labels.values(), reverse=True)[:k]
            idcg = sum((2**grade - 1) / math.log2(i + 2) for i, grade in enumerate(ideal))
            totals[f"ndcg_at_{k}"] += dcg / idcg if idcg else 0.0
    count = len(query_ids)
    return {**{key: round(value / count, 6) for key, value in totals.items()},
            "mrr": round(sum(reciprocal) / count, 6),
            "queries_without_results": int(no_results),
            "false_positive_rate_over_labeled_candidates": round(false_positives / max(1, sum(len(relevance[q]) for q in query_ids)), 6),
            "false_negative_rate_at_10": round(false_negatives_at_10 / max(1, sum(sum(grade > 0 for grade in relevance[q].values()) for q in query_ids)), 6),
            "false_negative_rate_at_20": round(false_negatives_at_20 / max(1, sum(sum(grade > 0 for grade in relevance[q].values()) for q in query_ids)), 6),
            "judged_candidate_coverage": round(covered_labeled_candidates / max(1, sum(len(relevance[q]) for q in query_ids)), 6),
            "queries_evaluated": count, "human_labeled_candidates": labeled_candidates,
            "label_coverage_required": True}
