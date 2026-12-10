# config.py
import os
from dotenv import load_dotenv

# Buscar .env en el mismo directorio que este archivo
env_path = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(dotenv_path=env_path)

class Config:
    # === Entorno de ejecución ===
    APP_ENV = os.getenv("APP_ENV", os.getenv("ENVIRONMENT", "development")).strip().lower()
    IS_PRODUCTION = (
        APP_ENV in {"production", "prod", "live"}
        or os.getenv("RENDER", "").strip().lower() == "true"
        or bool(os.getenv("RENDER_SERVICE_ID"))
    )

    # === Claves externas ===
    XAI_API_KEY = os.getenv("XAI_API_KEY")
    DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", XAI_API_KEY)
    MONGO_URI = os.getenv("MONGO_URI")
    DB_NAME = os.getenv("DB_NAME", "URLS")

    # === UF (valor para conversión CLP <-> UF) ===
    # Fuente única: UF_VALUE (env). Se mantiene UF_VALOR_CLP como alias de
    # compatibilidad; si solo está definida una, se usa esa.
    _UF_VALUE_ENV = os.getenv("UF_VALUE") or os.getenv("UF_VALOR_CLP") or "0"
    UF_VALUE = float(_UF_VALUE_ENV.replace(",", ".")) if _UF_VALUE_ENV else 0.0
    UF_VALOR_CLP = UF_VALUE  # alias heredado (no romper api_crm.py)
    UF_FECHA = os.getenv("UF_FECHA", "")
    UF_CACHE_COLLECTION = os.getenv("UF_CACHE_COLLECTION", "uf_cache")

    # === PROXIES ===
    USE_PROXIES = os.getenv("USE_PROXIES", "false").lower() == "true"
    PROXIES = os.getenv("PROXIES", "")  # Lista de proxies separados por coma
    PROXY_USER = os.getenv("PROXY_USER", "")
    PROXY_PASS = os.getenv("PROXY_PASS", "")
    # Session API key used by the connected WhatsApp session for message sends.
    WASENDER_TOKEN = os.getenv("WASENDER_TOKEN")
    # Account-level Personal Access Token required by GET /whatsapp-sessions
    # and the campaign's read-only account-wide usage guard. Never reuse the
    # session API key for account-level endpoints.
    WASENDER_PERSONAL_ACCESS_TOKEN = os.getenv("WASENDER_PERSONAL_ACCESS_TOKEN")
    WASENDER_WEBHOOK_SECRET = os.getenv("WASENDER_WEBHOOK_SECRET")
    WASENDER_BASE_URL = os.getenv("WASENDER_BASE_URL", "https://wasenderapi.com/api")
    OWNER_CAMPAIGN_ADMIN_WHATSAPP = os.getenv("OWNER_CAMPAIGN_ADMIN_WHATSAPP", "").strip()
    DAILY_REPORT_GROUP_ID = os.getenv("DAILY_REPORT_GROUP_ID")
    CAPTACION_WEEKLY_GROUP_ID = os.getenv("CAPTACION_WEEKLY_GROUP_ID", "").strip()
    PROCASA_COMMERCIAL_GROUP_ID = os.getenv("PROCASA_COMMERCIAL_GROUP_ID", "").strip()
    CAPTACION_WEEKLY_ADMIN_PHONE = os.getenv("CAPTACION_WEEKLY_ADMIN_PHONE", "+56983219804")
    CAPTACION_TEST_RECIPIENT = os.getenv("CAPTACION_TEST_RECIPIENT", "+56983219804").strip()
    CAPTACION_PRODUCTION_GROUP = os.getenv(
        "CAPTACION_PRODUCTION_GROUP", CAPTACION_WEEKLY_GROUP_ID or DAILY_REPORT_GROUP_ID or ""
    ).strip()
    CAPTACION_TEST_MODE = os.getenv("CAPTACION_TEST_MODE", "true").lower() == "true"
    # Distribution safety controls. Current operation has 7 active agents with
    # an approximate 10-contact daily target; the safe default admits two new
    # captaciones per agent per run (14 total) and stops an agent above the
    # current observed open-workload ceiling plus a small headroom.
    CAPTACION_DISTRIBUTION_BATCH_SIZE = max(1, int(os.getenv("CAPTACION_DISTRIBUTION_BATCH_SIZE", "14")))
    CAPTACION_DISTRIBUTION_MAX_PER_EXECUTIVE = max(
        1, int(os.getenv("CAPTACION_DISTRIBUTION_MAX_PER_EXECUTIVE", "2"))
    )
    CAPTACION_DISTRIBUTION_DYNAMIC_MAX_TOTAL = max(
        1, int(os.getenv(
            "CAPTACION_DISTRIBUTION_DYNAMIC_MAX_TOTAL",
            os.getenv("CAPTACION_DISTRIBUTION_BATCH_SIZE", "14"),
        ))
    )
    CAPTACION_DISTRIBUTION_AVAILABILITY_MAX_AGE_HOURS = max(
        1, int(os.getenv("CAPTACION_DISTRIBUTION_AVAILABILITY_MAX_AGE_HOURS", "24"))
    )
    CAPTACION_DISTRIBUTION_PREVIEW_TTL_SECONDS = max(
        60, int(os.getenv("CAPTACION_DISTRIBUTION_PREVIEW_TTL_SECONDS", "300"))
    )
    CAPTACION_MAX_OPEN_ASSIGNMENTS_PER_EXECUTIVE = max(
        1, int(os.getenv("CAPTACION_MAX_OPEN_ASSIGNMENTS_PER_EXECUTIVE", "350"))
    )
    CAPTACION_DISTRIBUTION_METRICS_COLLECTION = os.getenv(
        "CAPTACION_DISTRIBUTION_METRICS_COLLECTION", "captacion_distribution_runs"
    )
    CAPTACION_DISTRIBUTION_LOCK_COLLECTION = os.getenv(
        "CAPTACION_DISTRIBUTION_LOCK_COLLECTION", "captacion_distribution_locks"
    )
    CAPTACION_DISTRIBUTION_LOCK_TTL_SECONDS = max(
        30, int(os.getenv("CAPTACION_DISTRIBUTION_LOCK_TTL_SECONDS", "900"))
    )
    CAPTACION_DAILY_PRODUCTION_ENABLED = os.getenv("CAPTACION_DAILY_PRODUCTION_ENABLED", "false").lower() == "true"
    CAPTACION_DAILY_DELIVERY_COLLECTION = os.getenv(
        "CAPTACION_DAILY_DELIVERY_COLLECTION", "captacion_daily_deliveries"
    )
    CAPTACION_WEEKLY_REPORT_COLLECTION = os.getenv(
        "CAPTACION_WEEKLY_REPORT_COLLECTION", "captacion_weekly_reports"
    )
    CAPTACION_WEEKLY_DELIVERY_COLLECTION = os.getenv(
        "CAPTACION_WEEKLY_DELIVERY_COLLECTION", "captacion_weekly_deliveries"
    )
    CAPTACION_WEEKLY_PREVIEW_REQUIRED = False
    # Weekly Captación production controls are intentionally independent from
    # the daily report flags and fail closed until explicitly enabled.
    CAPTACION_WEEKLY_PRODUCTION_ENABLED = os.getenv("CAPTACION_WEEKLY_PRODUCTION_ENABLED", "false").lower() == "true"
    CAPTACION_WEEKLY_TEST_MODE = os.getenv("CAPTACION_WEEKLY_TEST_MODE", "true").lower() == "true"
    # Legacy name retained for compatibility with older diagnostics only.
    CAPTACION_WEEKLY_AUTOMATIC_SEND = os.getenv("CAPTACION_WEEKLY_AUTOMATIC_SEND", "false").lower() == "true"
    CAPTACION_WEEKLY_SCHEDULE_HOUR = 8
    CAPTACION_WEEKLY_SCHEDULE_MINUTE = 30
    CAPTACION_WEEKLY_RETRY_DEADLINE_HOUR = 12
    CAPTACION_WEEKLY_MAX_SEND_ATTEMPTS = 3
    CAPTACION_WEEKLY_PROMPT_VERSION = "captacion_weekly_writer_v4"

    @staticmethod
    def _valid_whatsapp_group(value):
        return bool(str(value or "").strip().endswith("@g.us"))

    @classmethod
    def resolve_daily_group_id(cls):
        for value in (cls.PROCASA_COMMERCIAL_GROUP_ID, cls.DAILY_REPORT_GROUP_ID, cls.CAPTACION_PRODUCTION_GROUP):
            if cls._valid_whatsapp_group(value):
                return str(value).strip()
        return ""

    @classmethod
    def resolve_weekly_group_id(cls):
        for value in (cls.PROCASA_COMMERCIAL_GROUP_ID, cls.CAPTACION_WEEKLY_GROUP_ID, cls.DAILY_REPORT_GROUP_ID, cls.CAPTACION_PRODUCTION_GROUP):
            if cls._valid_whatsapp_group(value):
                return str(value).strip()
        return ""
    CRM_WEEKLY_REPORT_GROUP_ID = os.getenv("CRM_WEEKLY_REPORT_GROUP_ID", "").strip()
    CRM_WEEKLY_REPORT_COLLECTION = os.getenv("CRM_WEEKLY_REPORT_COLLECTION", "crm_weekly_reports")
    CRM_WEEKLY_DELIVERY_COLLECTION = os.getenv("CRM_WEEKLY_DELIVERY_COLLECTION", "crm_weekly_deliveries")
    CRM_WEEKLY_EXECUTIVE_ORDER = os.getenv("CRM_WEEKLY_EXECUTIVE_ORDER", "Susana,Mariela,Erika,Paula,Pablo")
    CRM_WEEKLY_PREVIEW_REQUIRED = True
    CRM_WEEKLY_AUTOMATIC_SEND = False
    CRM_WEEKLY_SCHEDULE_HOUR = 8
    CRM_WEEKLY_SCHEDULE_MINUTE = 15
    # Fail closed until the canonical assignment -> delivery flow is deployed and verified.
    # Operational notifications are enabled by default. Deployments can still
    # use the environment variables as emergency kill switches.
    LEAD_HOT_NOTIFICATIONS_ENABLED = os.getenv("LEAD_HOT_NOTIFICATIONS_ENABLED", "true").lower() == "true"
    LEAD_HOT_RECONCILIATION_ENABLED = os.getenv("LEAD_HOT_RECONCILIATION_ENABLED", "false").lower() == "true"
    LEAD_COLD_DIGEST_ENABLED = os.getenv("LEAD_COLD_DIGEST_ENABLED", "false").lower() == "true"
    CRM_SLA_SHADOW_ENABLED = os.getenv("CRM_SLA_SHADOW_ENABLED", "false").lower() == "true"
    CRM_SLA_ALERTS_ENABLED = os.getenv("CRM_SLA_ALERTS_ENABLED", "false").lower() == "true"
    # SLA reassignment is implemented but intentionally disconnected from all
    # workers and disabled unless explicitly enabled in a controlled rollout.
    CRM_SLA_REASSIGNMENT_ENABLED = os.getenv(
        "CRM_SLA_REASSIGNMENT_ENABLED", "false"
    ).strip().lower() == "true"
    # Durable post-commit SLA notification delivery is independently gated
    # from evaluation and ownership reassignment.  Keep it fail-closed until
    # the production channel and consumer rollout are explicitly enabled.
    CRM_SLA_NOTIFICATION_CONSUMER_ENABLED = os.getenv(
        "CRM_SLA_NOTIFICATION_CONSUMER_ENABLED", "false"
    ).strip().lower() == "true"
    # Shared one-document human-management protection gate.  Keep separate so
    # the gate can be tested before the reassignment executor is enabled.
    CRM_SLA_TRANSACTION_GATE_ENABLED = os.getenv(
        "CRM_SLA_TRANSACTION_GATE_ENABLED", "false"
    ).strip().lower() == "true"
    # Server-side authorization and contact redaction for SLA-reassigned CRM
    # leads.  Keep disabled until the security-layer test suite is approved.
    CRM_SLA_SECURITY_LAYER_ENABLED = os.getenv(
        "CRM_SLA_SECURITY_LAYER_ENABLED", "false"
    ).strip().lower() == "true"
    CRM_SLA_TRANSACTION_MAX_ATTEMPTS = 3
    # Future-only automatic reassignment boundary.  It is intentionally empty
    # until Sol defines the production activation instant explicitly.
    CRM_SLA_REASSIGNMENT_CUTOVER_AT = os.getenv(
        "CRM_SLA_REASSIGNMENT_CUTOVER_AT", ""
    ).strip() or None
    # Shadow has its own immutable prospective boundary.  It must be set
    # explicitly for a controlled deployment; it is never derived from the
    # process start time.
    CRM_SLA_REASSIGNMENT_SHADOW_CUTOVER_AT = os.getenv(
        "CRM_SLA_REASSIGNMENT_SHADOW_CUTOVER_AT", ""
    ).strip() or None
    # Prospective SLA reassignment worker.  Both switches fail closed and are
    # intentionally independent from the transaction engine.  The worker
    # module is not imported by startup; these values only govern an explicit
    # invocation or a future, supervised loop.
    CRM_SLA_REASSIGNMENT_WORKER_ENABLED = os.getenv(
        "CRM_SLA_REASSIGNMENT_WORKER_ENABLED", "false"
    ).strip().lower() == "true"
    CRM_SLA_REASSIGNMENT_SHADOW_ENABLED = os.getenv(
        "CRM_SLA_REASSIGNMENT_SHADOW_ENABLED", "false"
    ).strip().lower() == "true"
    # Explicit, one-shot recovery for authenticated historical delivery
    # evidence.  Disabled by default and intentionally separate from the
    # reassignment engine so it cannot create cycles, send messages, or move
    # owners when enabled for a controlled startup.
    CRM_SLA_HISTORICAL_RECOVERY_ENABLED = os.getenv(
        "CRM_SLA_HISTORICAL_RECOVERY_ENABLED", "false"
    ).strip().lower() == "true"
    # Controlled one-shot repair of derived current-owner mirrors.  It is
    # intentionally disabled by default and must be turned off again after
    # the production startup has completed the repair and verification.
    CRM_CURRENT_OWNER_MIRROR_REPAIR_ENABLED = os.getenv(
        "CRM_CURRENT_OWNER_MIRROR_REPAIR_ENABLED", "false"
    ).strip().lower() == "true"
    CRM_SLA_HISTORICAL_RECOVERY_PAYLOAD = os.getenv(
        "CRM_SLA_HISTORICAL_RECOVERY_PAYLOAD", ""
    ).strip()
    CRM_SLA_REASSIGNMENT_WORKER_INTERVAL_SECONDS = int(os.getenv(
        "CRM_SLA_REASSIGNMENT_WORKER_INTERVAL_SECONDS", "60"
    ))
    CRM_SLA_REASSIGNMENT_BATCH_SIZE = int(os.getenv(
        "CRM_SLA_REASSIGNMENT_BATCH_SIZE", "25"
    ))
    CRM_WEEKLY_REPORT_GENERATION_ENABLED = os.getenv("CRM_WEEKLY_REPORT_GENERATION_ENABLED", "false").lower() == "true"
    CRM_WEEKLY_REPORT_SEND_ENABLED = os.getenv("CRM_WEEKLY_REPORT_SEND_ENABLED", "false").lower() == "true"
    CRM_LEGACY_DAILY_REPORT_ENABLED = os.getenv("CRM_LEGACY_DAILY_REPORT_ENABLED", "false").lower() == "true"
    CRM_INACTIVE_NUDGE_ENABLED = os.getenv("CRM_INACTIVE_NUDGE_ENABLED", "false").lower() == "true"
    CRM_BASE_URL = os.getenv("CRM_BASE_URL", "https://procasa-chatbot-yr8d.onrender.com")

    # Public visual-review switch for the aggregated, read-only leads dashboard.
    # Fail closed: enabling it must be an explicit Render environment setting.
    PUBLIC_LEADS_DASHBOARD_ENABLED = os.getenv(
        "PUBLIC_LEADS_DASHBOARD_ENABLED", "false"
    ).strip().lower() == "true"

    # Chatbot inbound batching.  The quiet window is renewed for every inbound
    # message, but a bounded total wait keeps an active conversation deliverable.
    CHATBOT_BATCH_QUIET_SECONDS = int(os.getenv("CHATBOT_BATCH_QUIET_SECONDS", "15"))
    CHATBOT_BATCH_MAX_WAIT_SECONDS = int(os.getenv("CHATBOT_BATCH_MAX_WAIT_SECONDS", "60"))
    CHATBOT_BATCH_MAX_REGENERATIONS = int(os.getenv("CHATBOT_BATCH_MAX_REGENERATIONS", "2"))
    # Bounded concurrency keeps one slow provider call from monopolizing the
    # chatbot worker while the durable batch/lease state preserves ordering per
    # conversation.  The queue clamps this value to a safe positive integer.
    CHATBOT_QUEUE_CONCURRENCY = max(int(os.getenv("CHATBOT_QUEUE_CONCURRENCY", "3")), 1)
    DEEPSEEK_CIRCUIT_FAILURE_THRESHOLD = max(
        int(os.getenv("DEEPSEEK_CIRCUIT_FAILURE_THRESHOLD") or "3"), 1
    )
    DEEPSEEK_CIRCUIT_COOLDOWN_SECONDS = max(
        int(os.getenv("DEEPSEEK_CIRCUIT_COOLDOWN_SECONDS") or "60"), 1
    )

    # === Phase 2 Management Enforcement Cutover ===
    # Cycles assigned before this timestamp are exempt from the new SLA policy.
    # They show as "Histórico" in the UI and are excluded from compliance metrics,
    # digest, SLA alerts, and escalations.  Management can still be registered.
    CRM_MANAGEMENT_ENFORCEMENT_CUTOVER_AT = os.getenv(
        "CRM_MANAGEMENT_ENFORCEMENT_CUTOVER_AT",
        "2026-07-23T22:00:00Z",
    )

    # === Phase 3 SLA Visual Cutover ===
    # Cycles assigned on or after this timestamp use differentiated SLA thresholds:
    # Lead: 120/150/180 min, Lead Hot: 30/45/60 min.
    # Pre-cutover cycles show as "Histórico" regardless of management status.
    CRM_SLA_VISUAL_CUTOVER_AT = os.getenv(
        "CRM_SLA_VISUAL_CUTOVER_AT",
        "2026-07-23T23:00:00Z",
    )
    CRM_SLA_VISUAL_ENABLED = os.getenv("CRM_SLA_VISUAL_ENABLED", "true").lower() == "true"

    # === Non-Hot Digest (lead qualification) ===
    # When enabled, accumulates non-HOT assignments and sends grouped notifications
    # every CRM_NON_HOT_DIGEST_WINDOW_MINUTES minutes per executive.
    CRM_NON_HOT_DIGEST_ENABLED = os.getenv("CRM_NON_HOT_DIGEST_ENABLED", "true").lower() == "true"
    # Shadow mode: builds & persists the digest record but never calls the provider.
    # Hardcoded: no env-var override. Post-canary activation.
    CRM_NON_HOT_DIGEST_SHADOW_MODE = False
    # Fixed accumulation window in minutes. First non-HOT assignment starts the clock.
    CRM_NON_HOT_DIGEST_WINDOW_MINUTES = int(os.getenv("CRM_NON_HOT_DIGEST_WINDOW_MINUTES", "10"))
    # Maximum property preview items in the WhatsApp message.
    CRM_NON_HOT_DIGEST_MAX_PREVIEW_ITEMS = int(os.getenv("CRM_NON_HOT_DIGEST_MAX_PREVIEW_ITEMS", "3"))
    # When a pending digest reaches this many leads, it is sent immediately
    # without waiting for the 10-minute window to expire.  0 = disabled.
    CRM_NON_HOT_DIGEST_MAX_LEADS_BEFORE_SEND = int(os.getenv("CRM_NON_HOT_DIGEST_MAX_LEADS_BEFORE_SEND", "0"))

    # TEMP: envío inmediato de digests no-HOT (pausa temporal de la ventana de
    # acumulación de 10 min). Mientras esté en "true" el aviso al ejecutivo sale
    # de inmediato. Para reactivar la ventana: set
    # CRM_NON_HOT_DIGEST_IMMEDIATE_SEND=false (o revertir este default).
    CRM_NON_HOT_DIGEST_IMMEDIATE_SEND = os.getenv("CRM_NON_HOT_DIGEST_IMMEDIATE_SEND", "true").lower() == "true"
    # Minimum seconds to wait between consecutive provider sends.  We use a
    # non-official Meta API, so sending many automated messages back-to-back can
    # trigger rate limits (HTTP 429) or a temporary block.
    CRM_NON_HOT_DIGEST_SEND_DELAY_SECONDS = float(os.getenv("CRM_NON_HOT_DIGEST_SEND_DELAY_SECONDS", "8"))

    # === WhatsApp outbound throttling (anti-bot) ===
    # We use a non-official Meta API (WASender).  To avoid bursts that look like
    # automation (and trigger 429 / temporary blocks), every outbound send waits
    # a random jittered interval after the previous one.  Applied globally in
    # whatsapp_client so it covers leads, digests and alert messages alike.
    # All traffic shares a provider floor. Customer replies may use that floor
    # without extra jitter; notifications and bulk automation keep their
    # slower class policy on top of the same shared gate.
    WHATSAPP_THROTTLE_ENABLED = True
    WHATSAPP_GLOBAL_MIN_SEND_INTERVAL_SECONDS = float(
        os.getenv("WHATSAPP_GLOBAL_MIN_SEND_INTERVAL_SECONDS", "5.2")
    )
    WHATSAPP_MIN_SEND_INTERVAL_SECONDS = 12.0
    WHATSAPP_SEND_JITTER_MAX_SECONDS = 8.0
    WHATSAPP_CUSTOMER_REPLY_MIN_SEND_INTERVAL_SECONDS = 2.0
    WHATSAPP_CUSTOMER_REPLY_JITTER_MAX_SECONDS = 1.0

    # === Prop360 (Convecta) periodic ingestion ===
    # Polls recent leads every PROP360_POLL_INTERVAL_SECONDS and ingests them
    # through ingest_lead_event (identity-based dedup against `leads`).
    PROP360_POLL_ENABLED = os.getenv("PROP360_POLL_ENABLED", "false").lower() == "true"
    PROP360_POLL_INTERVAL_SECONDS = int(os.getenv("PROP360_POLL_INTERVAL_SECONDS", "3600"))
    PROP360_POLL_WINDOW_HOURS = 72  # Normal hourly poll; historical audits run separately.

    # === After-hours notification policy ===
    # These flags control whether HOT notifications are deferred outside business
    # hours.  They do NOT affect the digest window, which is always 10 minutes
    # from the first non-HOT lead regardless of time of day.
    CRM_NOTIFICATION_BUSINESS_START = int(os.getenv("CRM_NOTIFICATION_BUSINESS_START", "9"))
    CRM_NOTIFICATION_BUSINESS_END = int(os.getenv("CRM_NOTIFICATION_BUSINESS_END", "19"))
    # After-hours hot mode: NEXT_BUSINESS_OPEN (queue for next opening) or ON_CALL_IMMEDIATE.
    CRM_AFTER_HOURS_HOT_MODE = os.getenv("CRM_AFTER_HOURS_HOT_MODE", "NEXT_BUSINESS_OPEN")

    # === SLA v2 shadow mode ===
    CRM_SLA_V2_SHADOW_ENABLED = os.getenv("CRM_SLA_V2_SHADOW_ENABLED", "false").lower() == "true"
    CRM_SLA_V2_LIVE_ENABLED = os.getenv("CRM_SLA_V2_LIVE_ENABLED", "false").lower() == "true"
    # Aggregation windows for non-HOT SLA alerts (minutes)
    CRM_NON_HOT_SLA_PRECRITICAL_AGGREGATION_MINUTES = int(os.getenv("CRM_NON_HOT_SLA_PRECRITICAL_AGGREGATION_MINUTES", "10"))
    CRM_NON_HOT_SLA_CRITICAL_AGGREGATION_MINUTES = int(os.getenv("CRM_NON_HOT_SLA_CRITICAL_AGGREGATION_MINUTES", "5"))
    # Cutover date for live SLA alerts. Before this date, all alerts are shadow.
    CRM_SLA_ALERTS_LIVE_CUTOVER_AT = os.getenv("CRM_SLA_ALERTS_LIVE_CUTOVER_AT", "2027-01-01T00:00:00Z")
    # Legacy hot creation is permanently disabled. New hot notifications use
    # crm_notifications_v1 exclusively. pending_notifications is read-only for
    # existing legacy documents.


    # === GMAIL ===
    GMAIL_USER = os.getenv("GMAIL_USER")
    GMAIL_PASSWORD = os.getenv("GMAIL_PASSWORD")
    ALERT_EMAIL_RECIPIENT = os.getenv("ALERT_EMAIL_RECIPIENT", os.getenv("GMAIL_USER", ""))

    # === COLECCIONES MONGO – CAMPAÑAS UPDATE PRICE ===
    COLLECTION_CONTACTOS = os.getenv("COLLECTION_CONTACTOS", "contactos")
    COLLECTION_RESPUESTAS = os.getenv("COLLECTION_RESPUESTAS", "price_updates")
    COLLECTION_WHATSAPP_ENVIADOS = os.getenv("COLLECTION_WHATSAPP_ENVIADOS", "whatsapp_price_updates")
    COLLECTION_CAMPANAS_LOG = "ajuste_precio"

    # === Modo y opciones ===
    SIMULATION_MODE = os.getenv("SIMULATION_MODE", "false").lower() == "true"
    STORE_SEPARATE_CHATS = os.getenv("STORE_SEPARATE_CHATS", "false").lower() == "true"
    APICHAT_TIMEOUT = int(os.getenv("APICHAT_TIMEOUT", 8))
    MAX_RETRIES = int(os.getenv("MAX_RETRIES", 2))
    TEST_PHONE = os.getenv("TEST_PHONE")

    # === Aprendizaje prospectivo global por teléfono ===
    # Un único kill switch controla lookup, identidad, auto-match y gate de
    # asignación. No existen flags operativos separados.
    PHONE_LEARNING_ENABLED = os.getenv("PHONE_LEARNING_ENABLED", "false").strip().lower() == "true"
    # Prospective global broker-phone reconciliation.  It is independent from
    # the lookup gate but follows the same feature boundary and remains
    # kill-switchable without touching historical identities.
    PHONE_RECONCILIATION_ENABLED = os.getenv("PHONE_RECONCILIATION_ENABLED", "true").strip().lower() == "true"
    PHONE_RECONCILIATION_WORKER_INTERVAL_SECONDS = max(
        1, int(os.getenv("PHONE_RECONCILIATION_WORKER_INTERVAL_SECONDS", "3"))
    )
    PHONE_RECONCILIATION_LEASE_SECONDS = max(
        10, int(os.getenv("PHONE_RECONCILIATION_LEASE_SECONDS", "120"))
    )
    PHONE_RECONCILIATION_MAX_ATTEMPTS = max(
        1, int(os.getenv("PHONE_RECONCILIATION_MAX_ATTEMPTS", "5"))
    )
    PHONE_RECONCILIATION_PAGE_SIZE = max(
        1, int(os.getenv("PHONE_RECONCILIATION_PAGE_SIZE", "100"))
    )

    # === Modelos DeepSeek / compatibilidad heredada ===
    # DeepSeek V4 Flash es el modelo único de producción. No permitir que un
    # DEEPSEEK_MODEL heredado del entorno vuelva a activar V4 Pro y dispare el
    # coste de la API; load_dotenv no reemplaza variables ya exportadas.
    DEEPSEEK_FLASH_MODEL = "deepseek-v4-flash"
    DEEPSEEK_MODEL_FAST = DEEPSEEK_FLASH_MODEL
    DEEPSEEK_MODEL_REASONER = DEEPSEEK_FLASH_MODEL
    DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL") or os.getenv("GROK_BASE_URL") or "https://api.deepseek.com"
    DEEPSEEK_TEMPERATURE = float(os.getenv("DEEPSEEK_TEMPERATURE") or os.getenv("GROK_TEMPERATURE") or "0.1")
    
    DEEPSEEK_MAX_TOKENS_FAST = int(os.getenv("DEEPSEEK_MAX_TOKENS_FAST") or "1500")
    DEEPSEEK_TIMEOUT_FAST = int(os.getenv("DEEPSEEK_TIMEOUT_FAST") or "30")
    
    DEEPSEEK_MAX_TOKENS_REASONER = int(os.getenv("DEEPSEEK_MAX_TOKENS_REASONER") or "4096")
    DEEPSEEK_TIMEOUT_REASONER = int(os.getenv("DEEPSEEK_TIMEOUT_REASONER") or "60")
    
    DEEPSEEK_RESPONSE_FORMAT = os.getenv("DEEPSEEK_RESPONSE_FORMAT") or ""

    # === DeepSeek Adjudicator (scraper classification) ===
    # El adjudicador también debe usar siempre Flash, independientemente de
    # cualquier variable heredada del chatbot o del despliegue.
    DEEPSEEK_ADJUDICATOR_MODEL = DEEPSEEK_FLASH_MODEL
    DEEPSEEK_ADJUDICATOR_ENABLED = os.getenv("DEEPSEEK_ADJUDICATOR_ENABLED", "false").lower() == "true"
    DEEPSEEK_ADJUDICATOR_TIMEOUT = int(os.getenv("DEEPSEEK_ADJUDICATOR_TIMEOUT") or "12")
    DEEPSEEK_ADJUDICATOR_MAX_CALLS = int(os.getenv("DEEPSEEK_ADJUDICATOR_MAX_CALLS") or "50")
    DEEPSEEK_ADJUDICATOR_MAX_TOKENS = int(os.getenv("DEEPSEEK_ADJUDICATOR_MAX_TOKENS") or "300")
    DEEPSEEK_ADJUDICATOR_THINKING = os.getenv("DEEPSEEK_ADJUDICATOR_THINKING", "false").lower() == "true"
    DEEPSEEK_ADJUDICATOR_PROMPT_VERSION = os.getenv("DEEPSEEK_ADJUDICATOR_PROMPT_VERSION") or "v0.2_flash_no_thinking"

    # Alias heredados para no romper módulos existentes durante la migración
    GROK_MODEL = DEEPSEEK_MODEL_FAST
    GROK_BASE_URL = DEEPSEEK_BASE_URL
    GROK_TEMPERATURE = DEEPSEEK_TEMPERATURE

    @staticmethod
    def get_captacion_collection(db):
        return db[Config.CAPTACION_COLLECTION_NAME]

    # === Seguimientos de captación: configuración criptográfica dedicada ===
    # No existe fallback intencionalmente. Los tokens nuevos deben detenerse
    # si la clave dedicada no fue inyectada por el entorno.
    FOLLOWUP_TOKEN_SECRET = os.getenv("FOLLOWUP_TOKEN_SECRET")
    FOLLOWUP_V1_COMPAT_ENABLED = os.getenv("FOLLOWUP_V1_COMPAT_ENABLED", "true").strip().lower() == "true"
    FOLLOWUP_TOKEN_MIN_SECRET_LENGTH = 32

    @classmethod
    def require_followup_token_secret(cls, *, version: int = 2) -> str:
        """Return the secret for one explicit token version, never a fallback."""
        if version == 2:
            value = str(cls.FOLLOWUP_TOKEN_SECRET or "").strip()
            if not value or len(value) < cls.FOLLOWUP_TOKEN_MIN_SECRET_LENGTH:
                raise RuntimeError("FOLLOWUP_TOKEN_SECRET is missing or too short")
            return value
        if version == 1 and cls.FOLLOWUP_V1_COMPAT_ENABLED:
            # v1 is legacy-only and is selected by its payload version. It is
            # never used to issue new tokens.
            value = str(cls.SECRET_KEY or "").strip()
            if value:
                return value
        raise RuntimeError("followup_token_legacy_compatibility_unavailable")

    @classmethod
    def validate_followup_token_configuration(cls) -> dict:
        """Validate startup prerequisites without exposing any secret value."""
        try:
            cls.require_followup_token_secret(version=2)
        except RuntimeError as exc:
            if cls.IS_PRODUCTION:
                raise RuntimeError(
                    "FOLLOWUP_TOKEN_SECRET must be configured before production startup"
                ) from exc
            return {"valid": False, "reason": "followup_token_secret_missing", "production": False}
        return {"valid": True, "version": 2, "production": bool(cls.IS_PRODUCTION)}

    @staticmethod
    def validate_adjudicator_model() -> None:
        """Valida que el modelo del adjudicador sea deepseek-v4-flash.
        Debe llamarse solo al inicializar el scraper/clasificador, NO al importar config."""
        model = Config.DEEPSEEK_ADJUDICATOR_MODEL
        if model != Config.DEEPSEEK_FLASH_MODEL:
            raise RuntimeError(
                f"DeepSeek model '{model}' is not allowed for Yapo adjudicator. "
                "Set DEEPSEEK_ADJUDICATOR_MODEL=deepseek-v4-flash in .env"
            )

    EMBEDDING_MODEL = "all-MiniLM-L6-v2"
    EMBEDDING_DIM = 384

    # === Colección de captación ===
    CAPTACION_COLLECTION_NAME = os.getenv("CAPTACION_COLLECTION_NAME", "propiedades_captacion")

    # === Parámetros de búsqueda ===
    MAX_DOCS = 1000
    TOP_K = 3
    HYBRID_WEIGHT = 0.7
    WEIGHTS = [0.3, 0.3, 0.4]
    SEMANTIC_THRESHOLD_BASE = 0.15
    PRIORITY_BOOST = 0.5
    PRIORITY_OFICINA = "INMOBILIARIA SUCRE SPA"

    # === Chatbot / colección ===
    HISTORIAL_MAX = 8
    COLLECTION_NAME = os.getenv("COLLECTION_NAME", "universo_cartera_prop360")
    PROPERTY_COLLECTION_NAME = os.getenv("PROPERTY_COLLECTION_NAME", "universo_cartera_prop360")
    
    # === Threshold / Configuración de Leads ===
    LEAD_ASSIGNMENT_THRESHOLD = int(os.getenv("LEAD_ASSIGNMENT_THRESHOLD", 40))

    # === Logs y claves ===
    LOG_LEVEL = "INFO"
    CORE_KEYS = ["operacion", "tipo", "comuna"]
    FEATURE_KEYS = ["precio_clp","precio_uf","dormitorios", "banos", "estacionamientos"]

    # === GOOGLE OAUTH (opcional) ===
    GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
    GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
    GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000/auth/google/callback")

    # === GOOGLE DRIVE (cuenta de servicio + Unidad Compartida) ===
    GDRIVE_CREDENTIALS_JSON = os.getenv("GDRIVE_CREDENTIALS_JSON")
    GDRIVE_VISITAS_FOLDER_ID = os.getenv("GDRIVE_VISITAS_FOLDER_ID", "195216J83gisBPMcpV6e-Y4yju3GxGnPT")
    GDRIVE_CONVENIOS_FOLDER_ID = os.getenv("GDRIVE_CONVENIOS_FOLDER_ID", "1GYoZXzRWAslZjprwn9980MXPx9rN3bes")
    # Email con el que se comparten automáticamente las carpetas/archivos creados por el Service Account
    GDRIVE_SHARE_EMAIL = os.getenv("GDRIVE_SHARE_EMAIL", "")

    # === CLAVE SECRETA PARA SESIONES (OBLIGATORIA) ===
    SECRET_KEY = os.getenv("SECRET_KEY", "procasa_stable_secret_session_key_2025_hq")
    # if not SECRET_KEY:
    #     import secrets
    #     SECRET_KEY = secrets.token_hex(32)
