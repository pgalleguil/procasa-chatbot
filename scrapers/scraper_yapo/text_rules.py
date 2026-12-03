"""Deterministic third-stage text evidence. No API calls or fuzzy identity claims."""
import re
from html import unescape
from .classifier_rules import normalize_text, analyze_owner_language

# Keep the text by sentence/line. A brand elsewhere in an ad must not be
# attributed to the publisher just because the ad contains a commercial word.
NEGATIVE = re.compile(r"\b(?:no|sin|nunca|abstenerse|exento|libre de|no contactar|no trabajo|no trabajamos)\b")
THIRD_PARTY = re.compile(r"\b(?:cerca de|cercano a|al lado de|frente a|a pasos de|junto a|construid[oa] por|desarrollad[oa] por|compre a|compramos a|compre con|adquirid[oa] (?:a|por)|tasad[oa] por|anteriormente|antes|publicad[oa] anteriormente|de un tercero|del comprador|corredor externo|corredora externa|recomienda|comparar|segun)\b")
ROLE = re.compile(r"\b(?:soy|somos)\s+(?:(?:un|una|el|la)\s+)?(?:corredor(?:a)?(?:\s+de\s+propiedades)?|agente inmobiliari[oa]|asesor(?:a)? inmobiliari[oa])\b|\b(?:ofrezco|ofrecemos|brindamos|prestamos)\s+(?:servicios?\s+)?(?:de\s+)?(?:corretaje|intermediacion inmobiliaria)\b")
FEE = re.compile(r"\b(?:honorarios|comision(?:es)?)\s+(?:(?:de|del|por)\s+)?(?:corretaje|intermediacion inmobiliaria|corredor(?:a)?)\b|\b(?:cobro|cobramos|nuestros honorarios|nuestra comision|mis honorarios|mi comision)\b.{0,45}\b(?:corretaje|comision|honorarios)\b")
PERCENT_FEE = re.compile(r"\b(?:comisi[oó]n(?:es)?|honorarios)\s*(?:de|del|:)?\s*\d+(?:[.,]\d+)?\s*%\s*(?:\+\s*iva|m[aá]s\s+iva)\b", re.I)
BRAND_PRE = re.compile(r"(?:^|\b)(?:vende|vendemos|arrienda|arrendamos|comercializa|gestiona|ofrece|presenta|publica|publicado por|a cargo de|contactar a|contacto|corredora|corredor|somos|atte|atentamente|equipo)\s*$")
BRAND_POST = re.compile(r"^(?:vende|vendemos|arrienda|arrendamos|presenta|ofrece|ofrecemos|gestiona|comercializa|asesora|codigo|cod)\b")
UNKNOWN_SIGNATURE = re.compile(r"^(?:vende|arrienda|comercializa|gestiona|contacto|contactar a)\s+(?:[a-z0-9]+\s+){1,4}(?:propiedades|corretaje|inmobiliaria)\b|\b(?:[a-z0-9]+\s+){1,4}(?:propiedades|corretaje|inmobiliaria)\s+(?:vende|arrienda|comercializa|gestiona)\b")
# These are weak market phrases, not owner or broker proof. They remain
# review signals and never promote a property to probable owner by themselves.
WEAK = re.compile(r"\b(?:agende (?:su|tu) visita|agenda (?:tu|su) visita|gestionamos (?:tu|su) credito|asesoria hipotecaria|orden de visita|nuestra cartera|codigo de propiedad|canje con corredores)\b")


def segments(row):
    seen = set()
    for field in ("title", "description", "descripcion"):
        raw = str(row.get(field) or "")
        if not raw or (field != "title" and raw in seen):
            continue
        seen.add(raw)
        plain = re.sub(r"<(?:br\b[^>]*|/p|/div|/li)>", "\n", unescape(raw), flags=re.I)
        plain = re.sub(r"<[^>]*>", " ", plain)
        # Avoid splitting decimal percentages (2.5%) and dotted abbreviations.
        for fragment in re.split(r"[\r\n;!?]+|(?<!\d)\.(?=\s|$)", plain):
            fragment = fragment.strip()
            if fragment:
                yield field, fragment, normalize_text(fragment)


def brand_candidates(row, brand_index):
    """Find exact registry names in title/description using bounded token windows."""
    found = {}
    for _, _, normalized in segments(row):
        tokens = normalized.split()
        for start in range(len(tokens)):
            if tokens[start] not in brand_index:
                continue
            for alias, ref in brand_index[tokens[start]]:
                parts = alias.split()
                if tokens[start:start + len(parts)] == parts:
                    found[(alias, ref)] = {"alias": alias, "registry_identity_id": ref}
    return list(found.values())


def _brand_attribution(raw, normalized, alias, field):
    # Normalize matching, but require entire words and a first-party role,
    # structured header or standalone signature. Bare mentions are ambiguous.
    match = re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", normalized)
    if not match:
        return ""
    if NEGATIVE.search(normalized) or THIRD_PARTY.search(normalized):
        return "third_party_or_negated"
    before = normalized[:match.start()].strip()
    after = normalized[match.end():].strip()
    if BRAND_PRE.search(before) or (not before and BRAND_POST.search(after)):
        return "advertiser_signature"
    if not before and not after and field != "title":
        return "advertiser_signature"
    # A registered brand at the start of an ad followed by a clear delimiter
    # is a standard commercial header, e.g. PROCASA - Código 53659.
    if not before:
        raw_header = re.match(r"^\s*(.{1,100}?)\s*(?:[:|–—]|-(?=\s))\s*\S", raw)
        if raw_header and normalize_text(raw_header.group(1)) == alias:
            return "advertiser_signature"
    return "mention_only"


def classify_text(row):
    registry = row.get("broker_registry_match") or {}
    candidates = registry.get("text_brand_candidates") or []
    owner_language = analyze_owner_language(row)
    owners = [dict(x) for x in owner_language["owner_declarations"]
              if x.get("attribution") == "advertiser_declaration_candidate"
              and x.get("strength") == "ALTA"]
    owner_conflict = bool(owner_language["owner_negations"] or owner_language["owner_third_party_mentions"]
                          or owner_language["family_or_representative_signals"])
    broker, weak, mentions = [], [], []
    def add(target, rule, field, fragment, **extra):
        item = {"rule_id": rule, "field": field, "fragment": fragment[:240], **extra}
        if item not in target:
            target.append(item)
    for field, raw, normalized in segments(row):
        for item in candidates:
            alias = str(item.get("alias") or "")
            if not alias:
                continue
            attribution = _brand_attribution(raw, normalized, alias, field)
            if not attribution:
                continue
            target = broker if attribution == "advertiser_signature" else mentions
            add(target, "TEXT_REGISTERED_BRAND_SIGNATURE" if target is broker else "TEXT_BRAND_MENTION",
                field, raw, family="registered_brand", strength="ALTA" if target is broker else "BAJA",
                attribution=attribution, registry_alias=alias,
                registry_identity_id=item.get("registry_identity_id"))
        if NEGATIVE.search(normalized) or THIRD_PARTY.search(normalized):
            continue
        if ROLE.search(normalized):
            add(broker, "TEXT_EXPLICIT_BROKER_ROLE", field, raw, family="broker_role", strength="ALTA")
        if FEE.search(normalized) or PERCENT_FEE.search(raw):
            add(broker, "TEXT_BROKERAGE_FEE", field, raw, family="brokerage_fee", strength="MEDIA")
        if UNKNOWN_SIGNATURE.search(normalized):
            add(broker, "TEXT_COMMERCIAL_SIGNATURE", field, raw, family="business_signature", strength="MEDIA")
        if WEAK.search(normalized):
            add(weak, "TEXT_COMMERCIAL_CONTEXT", field, raw, family="commercial_context", strength="BAJA")
    # Mention-only brands need review, not automatic exclusion; negative or
    # third-party references don't count as first-party commercial activity.
    ambiguous_brand = any(x.get("attribution") == "mention_only" for x in mentions)
    contradictions = []
    if owners and broker:
        contradictions.append({"rule_id": "TEXT_OWNER_AND_BROKER_CONFLICT",
                               "reason": "Declaración de propietario y señales de corretaje simultáneas."})
    if owner_conflict:
        contradictions.append({"rule_id": "TEXT_OWNER_ATTRIBUTION_CONFLICT",
                               "reason": "Negación, referencia a tercero o representación."})
    if registry.get("conflict"):
        contradictions.append({"rule_id": "TEXT_REGISTRY_IDENTITY_CONFLICT",
                               "reason": "Identidades distintas coinciden con el registro."})
    if broker and not contradictions:
        strong = any(x["strength"] == "ALTA" for x in broker)
        state = "CORREDOR_SEGURO" if strong else "CORREDOR_PROBABLE"
        reason = "Firma de corredora registrada o declaración explícita de corretaje." if strong else "Indicios comerciales explícitos en el texto; requiere verificación."
    elif owners and not contradictions and not ambiguous_brand and not weak and not broker and registry.get("available") is True:
        state = "DUEÑO_PROBABLE"
        reason = "Declaración atribuible de venta propia, sin señal comercial contradictoria. No acredita titularidad."
    else:
        state = "INCIERTO"
        reason = "Evidencia insuficiente o contradictoria; requiere revisión del equipo comercial."
    return {"state": state, "classification_state": state, "reason": reason, "classification_reason": reason,
            "source": "deterministic_text_rules", "text_analysis_mode": "RULES_ONLY",
            "broker_evidence": broker, "owner_evidence": owners,
            "text_weak_evidence": weak, "text_brand_mentions": mentions,
            "owner_support_signals": owner_language["owner_support_signals"],
            "family_or_representative_signals": owner_language["family_or_representative_signals"],
            "contradictions": contradictions,
            "classification_rule_ids": list(dict.fromkeys(x["rule_id"] for x in broker + owners + weak + mentions + contradictions)),
            "evidence": list(dict.fromkeys(x["fragment"] for x in broker + owners + weak + mentions)),
            "evidence_strength": "ALTA" if state == "CORREDOR_SEGURO" else "MEDIA" if state != "INCIERTO" else "INSUFICIENTE",
            "confidence": None, "confidence_type": "rules_not_calibrated_probability",
            "owner_classification_confirmed": False,
            "commercial_route": "CANJE_POTENCIAL" if state.startswith("CORREDOR") else "CAPTACION_POTENCIAL" if state == "DUEÑO_PROBABLE" else "REVISION",
            "requires_review": state != "CORREDOR_SEGURO", "assignment_ready": False, "exclude_from_assignment": True,
            "deepseek_required": False, "deepseek_call_executed": False, "deepseek_status": "DISABLED_RULES_ONLY"}
