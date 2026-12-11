# Captación WhatsApp — piloto de integración aislado
- Default OFF: PROCASA_CAPTACION_WA_ENABLED=0, PROCASA_CAPTACION_WA_SEND_ENABLED=0.
- Before enabling: run production CI and regression suite, create the thread/time
  index using captacion_whatsapp.ensure_indexes(get_db()), verify current session
  bindings, perform a controlled test with an authorized test property and phone.
- Keep the existing manual owner-phone entry, save, button and message templates.
  Link automatically on the existing Send button; never expose scraper phones. Only
  capture future signed text events with provider timestamps. Existing leads,
  pending owner visit inquiries, and QA pilot keep precedence. No historical import,
  media, AI, automated follow-up, KPI changes or management credit.
- Current immutable assignment and consistent contact phone are mandatory.
  Legacy name-only assignment, missing assignment cycle, lead overlap and second property on the same
  session/phone are blocked. No cross-property reassignment of historical chats.
- Enable both flags for an authorized test property and verify outgoing and incoming events. Disable capture through the feature flag or per thread.
- Direct send uses: existing approved send-session allowlist
  plus forced provider sender identity verification. API acceptance is not delivery.
  Signed webhook is the only source of visible history. A confirmed disconnected
  session permits a second explicit click to open the WhatsApp Web composer;
  the server rechecks status and prior non-send. Uncertain sends never fall back. An uncertain dispatch
  locks further API sending on that thread; inspect provider and dispatch evidence
  before manually resolving the lock. Never automatically retry.
- Separate collections: captacion_whatsapp_threads, captacion_whatsapp_messages,
  captacion_whatsapp_dispatches. No write to leads. History limited to 100 recent
  text events, refreshed on modal open or user action; no background polling.
- Pilot exclusions: history is only visible to the current assigned active agent
  with the same linked session/phone and assignment cycle; existing privileged CRM roles
  have read-only access to the current assignment, not send/link privileges.
  Multi-property contacts, LID-only recovery not already resolved by the shared
  webhook, media, opt-out semantics beyond explicit literal phrases, and
  cross-cycle historical reconciliation require separate review.

- Whole-second initial outgoing echoes require an exact matching commercial dispatch; inbound time gates remain strict. Manual fallback acquires a thread lock while consuming its one-time authorization.
