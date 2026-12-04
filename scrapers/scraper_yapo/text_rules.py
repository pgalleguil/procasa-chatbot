"""Deterministic third-stage text evidence. No API calls or fuzzy identity claims."""
import re
from html import unescape
from .classifier_rules import (normalize_text, analyze_owner_language,
                               _confirmed_identity_values, _explicit_seller_contact_mismatch,
                               classify_obvious_broker)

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


# Audit of the full unresolved pilot: a brokerage may sign its ad with an
# unknown brand or describe itself as a real-estate consultancy.
EXPLICIT_BROKER_SIGNATURE = re.compile(
    r"^(?:vende|arrienda|comercializa|gestiona|publica)\s+"
    r"(?:[a-z0-9]+\s+){1,5}(?:corredores|corredoras|corretaje|corredor(?:a)?\s+de\s+propiedades)\b|"
    r"^(?:consultora inmobiliaria|consultores inmobiliarios|consultor inmobiliario|"
    r"asesoria inmobiliaria|agencia inmobiliaria)\s+(?:ofrece|ofrecemos|vende|arrienda|presenta|comercializa|gestiona)\b"
)
TRANSACTION_COMMISSION = re.compile(
    r"\b(?:mas|m[aá]s|\+)\s*\d+(?:[.,]\d+)?\s*%\s*(?:de\s+|pago\s+por\s+|por\s+)?comisi[oó]n\b|"
    r"\b\d+(?:[.,]\d+)?\s*%\s+(?:pago\s+por|por|de)\s+comisi[oó]n\b|"
    r"\b(?:comisi[oó]n|honorarios)\s+(?:de\s+)?(?:venta|arriendo)\s*:?\s*\d+(?:[.,]\d+)?\s*%",
    re.I
)
OWNER_POSSESSIVE_ADJECTIVE = re.compile(
    r"\b(?:vendo|vendemos|arriendo|arrendamos)\s+(?:mi|mis|nuestra|nuestro|nuestras|nuestros)\s+"
    r"(?:(?:hermosa|hermoso|linda|lindo|amplia|amplio|preciosa|precioso|propia|propio|acogedora|acogedor)\s+){0,3}"
    r"(?:casa|casas|departamento|departamentos|propiedad|propiedades|vivienda|terreno)\b"
)
OWNER_DIRECT_PLURAL = re.compile(
    r"\b(?:vendemos|arrendamos)\s+direct(?:o|a|os|as|amente)\s+"
    r"(?:los|las)\s+(?:duenos|duenas|propietarios|propietarias)\b"
)
NEGATED_OWNER_CLAIM = re.compile(r"\b(?:no|nunca)\s+(?:vendo|vendemos|arriendo|arrendamos|soy|somos)\b")
NEUTRAL_VISIT_CTA = re.compile(r"^(?:consulte y |consultar y )?(?:agende|agenda)\s+(?:su|tu)\s+visita(?: hoy)?$")

OWNER_ATTRIBUTE_SOURCE = "yapo_listing_attribute_tipo_anunciante"
OWNER_ATTRIBUTE_VALUES = {"propietario", "propietaria", "dueno", "duena", "particular"}
PROFESSIONAL_TYPES = {"agente", "agente inmobiliario", "profesional", "professional", "empresa", "corredor", "corredora", "broker"}
OWNER_OWN_SALE = re.compile(r"\b(?:vende|arrienda|alquila)\s+(?:su|el|la)\s+propi[oa]\s+(?:duen[oa]|propietari[oa])\b")
OTHER_CONTACT_OWNER = re.compile(r"\b(?:trato|contacto|comunicarse)\s+direct[oa](?:mente)?\s+con\s+(?:el\s+|la\s+|los\s+|las\s+)?(?:duen[oa]s?|propietari[oa]s?)\b")
MARKETING_CONTEXT = re.compile(r"\b(?:contactenos|contactanos|agendamos visitas|coordinamos visitas|te asesoramos|le asesoramos|asesoramos en|gestionamos el credito|ayudamos a gestionar|canje|cartera de propiedades|comision de venta|comision del comprador)\b")


def _has_unnegated_broker_cue(normalized: str) -> bool:
    """Ignore broker words that are explicitly negated in the same clause.

    Owner ads commonly say "sin corredores ni comisión" or "no contactar
    corredores". Those are not brokerage claims. A positive cue after a
    contrast ("pero cobramos comisión") remains visible because contrast and
    clause punctuation reset the negation scope.
    """
    patterns = (ROLE, FEE, PERCENT_FEE, TRANSACTION_COMMISSION)
    negation = re.compile(r"\b(?:no|sin|nunca|abstenerse|exento|libre de|no contactar|no trabajo|no trabajamos)\b")
    contrast = re.compile(r"\b(?:pero|aunque|sin embargo|no obstante)\b")
    def is_negated_at(position: int) -> bool:
        prefix = normalized[max(0, position - 100):position]
        # Commas and sentence boundaries end a local negated phrase.
        prefix = re.split(r"[,;.!?\r\n]", prefix)[-1]
        negations = list(negation.finditer(prefix))
        if not negations:
            return False
        last_negation = negations[-1]
        tail = prefix[last_negation.end():]
        if contrast.search(tail):
            return False
        return len(tail.split()) <= 5

    for pattern in patterns:
        for match in pattern.finditer(normalized):
            if not is_negated_at(match.start()):
                return True
    # This signature pattern begins at the sentence verb (e.g. "vende ...").
    # Check the actual brokerage term, or it mistakes "vende su dueña, sin
    # corredores" for a commercial signature merely because it starts "vende".
    signature_target = re.compile(r"\b(?:corredores|corredoras|corretaje|corredor(?:a)?\s+de\s+propiedades|consultora\s+inmobiliaria|consultores\s+inmobiliarios|consultor\s+inmobiliario|asesoria\s+inmobiliaria|agencia\s+inmobiliaria)\b")
    for signature in EXPLICIT_BROKER_SIGNATURE.finditer(normalized):
        target = signature_target.search(normalized, signature.start(), signature.end())
        if target and not is_negated_at(target.start()):
            return True
    return False


# A contact signature may follow the label on a separate HTML line.
# Require a capitalized multi-token personal name; do not mistake phone,
# channel or generic appointment instructions for a person's identity.
NAMED_CONTACT = re.compile(
    r"(?:^|[^\w])\s*(?:[Cc]ontacto|[Cc]ontactar(?:se)?\s+(?:a|al)|[Cc]omunicarse\s+con)"
    r"\s*:?\s*(?:\+?\d[\d\s().-]{6,}\s*)?"
    r"([A-ZÁÉÍÓÚÜÑ][a-záéíóúüñ'-]+(?:[ \t]+(?:de|del|la|los|las|[A-ZÁÉÍÓÚÜÑ][a-záéíóúüñ'-]+)){0,4})"
    r"(?=\s*(?:[\r\n.!?;,:]|$))"
)
GENERIC_CONTACT = {"informacion", "whatsapp", "telefono", "celular", "correo", "numero",
                   "fono", "interesados", "visita", "visitas", "contacto", "ventas", "via", "por"}


def _registered_brand_named_contacts(row):
    """Return exact registered brands used as first-party named contacts."""
    registry = row.get("broker_registry_match") or {}
    candidates = registry.get("text_brand_candidates") or []
    if not candidates:
        return set()
    contact_names = set()
    for field in ("description", "descripcion"):
        raw = str(row.get(field) or "")
        if not raw:
            continue
        plain = re.sub(r"<(?:br\b[^>]*|/p|/div|/li)>", "\n", unescape(raw), flags=re.I)
        plain = re.sub(r"<[^>]*>", " ", plain)
        contacts = {
            normalize_text(match.group(1))
            for match in NAMED_CONTACT.finditer(plain)
        }
        if not contacts:
            continue
        signature_segments = [
            normalized
            for segment_field, _, normalized in segments(row)
            if segment_field == field
        ]
        for item in candidates:
            alias = normalize_text(str(item.get("alias") or ""))
            if alias and alias in contacts and any(
                _brand_attribution(segment, segment, alias, field) == "advertiser_signature"
                for segment in signature_segments
            ):
                contact_names.add(alias)
    return contact_names


def _named_contact_conflict(row, *, ignore_contacts=None):
    """Check explicit named contacts, including a single-token publisher alias.

    An unrelated name is a review signal, never an automatic broker label.
    """
    names = []
    for field in ("publicador_visible", "contact_name", "seller_name", "seller_jsonld_name"):
        value = _confirmed_identity_values(row).get(field)
        if value:
            names.append(set(normalize_text(value).split()))
    if not names:
        return ""
    raw = str(row.get("description") or row.get("descripcion") or "")
    plain = re.sub(r"<(?:br\b[^>]*|/p|/div|/li)>", "\n", unescape(raw), flags=re.I)
    plain = re.sub(r"<[^>]*>", " ", plain)
    for match in NAMED_CONTACT.finditer(plain):
        normalized_contact = normalize_text(match.group(1))
        if normalized_contact in (ignore_contacts or set()):
            continue
        tokens = set(normalized_contact.split())
        if not tokens or tokens & GENERIC_CONTACT:
            continue
        if not any(tokens & known for known in names):
            return match.group(1)
    return ""


def _description_has_substance(row):
    """Do not promote a bare 'Casa' or a nearly empty description using metadata alone."""
    description = str(row.get("description") or row.get("descripcion") or "")
    plain = normalize_text(re.sub(r"<[^>]*>", " ", unescape(description)))
    tokens = [token for token in plain.split() if token not in {"de", "la", "el", "en", "y", "con", "un", "una", "se"}]
    return len(tokens) >= 6 and len(set(tokens)) >= 5


def _owner_corroboration(row):
    """A portal's self-reported owner attribute supports probability, not title.
    
    A missing more-ads section is explicitly unknown, never a completed profile
    search. Permit probable owner only with positive structured evidence,
    attributable identity and no observed risk; all candidates remain held.
    """
    registry = row.get("broker_registry_match") or {}
    rail = row.get("publisher_more_ads") or {}
    profile = row.get("publisher_profile_context") or {}
    if not isinstance(rail, dict):
        rail = {}
    if not isinstance(profile, dict):
        profile = {}
    current = str(row.get("listing_id") or "")
    pid = str(row.get("seller_profile_id") or "").strip()
    identities = _confirmed_identity_values(row)
    name_ok = any(normalize_text(str(identities.get(field) or "")) not in
                  {"", "particular", "propietario", "propietaria", "dueno", "duena", "usuario", "sin nombre"}
                  for field in ("publicador_visible", "contact_name", "seller_name", "seller_jsonld_name"))
    attribute = normalize_text(str(row.get("listing_advertiser_type") or ""))
    type_source = row.get("listing_advertiser_type_source")
    positive = attribute in OWNER_ATTRIBUTE_VALUES and type_source == OWNER_ATTRIBUTE_SOURCE
    professional = attribute in PROFESSIONAL_TYPES or normalize_text(str(row.get("seller_type") or "")) in PROFESSIONAL_TYPES
    rail_ids = {str(x) for x in (rail.get("real_estate_listing_ids") or []) if str(x).isdigit() and str(x) != current}
    cards = profile.get("observed_listings") or []
    other_profile_ids = {str(x.get("listing_id") or "") for x in cards
                         if isinstance(x, dict) and str(x.get("listing_id") or "").isdigit()
                         and str(x.get("listing_id")) != current}
    try:
        extra_count = max(0, int(rail.get("real_estate_listing_count") or 0))
    except (ValueError, TypeError):
        extra_count = 1
    profile_complete = bool(pid and str(profile.get("seller_profile_id") or "") == pid
                            and profile.get("status") == "OBSERVED"
                            and profile.get("profile_enumeration_complete") is True
                            and profile.get("enumeration_scope") == "exact_seller_profile_page")
    rail_status = str(rail.get("status") or "").lower()
    profile_status = str(profile.get("status") or "").upper()
    unresolved_activity = bool(rail_ids or other_profile_ids or extra_count or
                               rail_status in {"blocked", "invalid", "error"} or
                               profile_status in {"BLOCKED", "ERROR", "INVALID", "NO_VERIFICADO"} and
                               any(word in str(profile.get("reason") or "").lower() for word in ("block", "error", "fail")))
    # F2 already evaluated all attributed candidates against actual properties.
    # Proven republications do not veto owner promotion; unknown candidates do.
    activity = row.get("property_activity_audit")
    if isinstance(activity, dict) and activity.get("policy") == "distinct_properties_not_listing_ids":
        unresolved_activity = bool(activity.get("distinct") or activity.get("unresolved") or
                                   profile_status in {"BLOCKED", "ERROR", "INVALID", "NO_VERIFICADO"} and
                                   any(word in str(profile.get("reason") or "").lower() for word in ("block", "error", "fail")))
    valid = str(row.get("html_validation_status") or "").upper() == "OK" and row.get("filter_status") == "PASA"
    no_match = registry.get("available") is True and registry.get("matched") is False and not registry.get("conflict")
    description_substantial = _description_has_substance(row)
    description = str(row.get("description") or row.get("descripcion") or "")
    expected_len = row.get("descripcion_len")
    length_matches = not isinstance(expected_len, int) or expected_len == len(description)
    alternate = str(row.get("descripcion") or "")
    copies_match = not alternate or not row.get("description") or alternate == description
    description_complete = bool(description.strip() and not row.get("descripcion_is_truncated")
                                and length_matches and copies_match
                                and row.get("descripcion_source") not in {"missing_full_description", "html_text_fallback", "article"})
    return {"portal_owner_attribute": positive, "professional_type": professional,
            "publisher_identity_confirmed": name_ok, "profile_id_available": pid.isdigit(),
            "profile_enumeration_complete": profile_complete,
            "additional_real_estate_ads_observed": len(rail_ids | other_profile_ids),
            "activity_unresolved": unresolved_activity, "rail_status": rail_status or "unknown",
            "registry_checked_no_match": no_match, "valid_in_scope": valid,
            "description_substantial": description_substantial,
            "description_complete": description_complete,
            "eligible": bool(positive and name_ok and pid.isdigit() and valid and no_match
                             and not professional and not unresolved_activity and description_substantial),
            "profile_scope": "COMPLETE_OBSERVED" if profile_complete else "INCOMPLETE_NOT_PROOF_OF_SINGLE_AD"}


def classify_text(row):
    registry = row.get("broker_registry_match") or {}
    candidates = registry.get("text_brand_candidates") or []
    owner_language = analyze_owner_language(row)
    owners = [dict(x) for x in owner_language["owner_declarations"]
              if x.get("attribution") == "advertiser_declaration_candidate"
              and x.get("strength") == "ALTA"]
    owner_conflict = bool(owner_language["owner_negations"] or owner_language["owner_third_party_mentions"]
                          or owner_language["family_or_representative_signals"])
    corroboration = _owner_corroboration(row)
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
        # A prohibition against brokers is not a negation of the following
        # ownership statement, e.g. "No llamar corredores ... vendemos directos los dueños".
        direct_owner = OWNER_OWN_SALE.search(normalized) or OWNER_POSSESSIVE_ADJECTIVE.search(normalized) or OWNER_DIRECT_PLURAL.search(normalized)
        if direct_owner and not NEGATED_OWNER_CLAIM.search(normalized) and not THIRD_PARTY.search(normalized):
            add(owners, "TEXT_OWNER_OWN_SALE", field, raw, family="owner_explicit",
                strength="ALTA", attribution="advertiser_declaration_candidate")
        if OTHER_CONTACT_OWNER.search(normalized):
            owner_conflict = True
        if NEGATIVE.search(normalized) or THIRD_PARTY.search(normalized):
            # A positive broker cue in another clause remains a review veto,
            # while direct-sale disclaimers ("sin corredores ni comisión")
            # do not become commercial evidence by containing those words.
            if _has_unnegated_broker_cue(normalized):
                add(weak, "TEXT_AMBIGUOUS_COMMERCIAL_CLAUSE", field, raw, family="commercial_context", strength="BAJA")
            continue
        if ROLE.search(normalized):
            add(broker, "TEXT_EXPLICIT_BROKER_ROLE", field, raw, family="broker_role", strength="ALTA")
        if EXPLICIT_BROKER_SIGNATURE.search(normalized):
            add(broker, "TEXT_EXPLICIT_BROKER_SIGNATURE", field, raw, family="business_signature", strength="ALTA")
        if FEE.search(normalized) or PERCENT_FEE.search(raw) or TRANSACTION_COMMISSION.search(raw):
            add(broker, "TEXT_BROKERAGE_FEE", field, raw, family="brokerage_fee", strength="MEDIA")
        if UNKNOWN_SIGNATURE.search(normalized):
            add(broker, "TEXT_COMMERCIAL_SIGNATURE", field, raw, family="business_signature", strength="MEDIA")
        if WEAK.search(normalized) or MARKETING_CONTEXT.search(normalized):
            add(weak, "TEXT_COMMERCIAL_CONTEXT", field, raw, family="commercial_context", strength="BAJA")
    # Mention-only brands need review, not automatic exclusion; negative or
    # third-party references don't count as first-party commercial activity.
    ambiguous_brand = any(x.get("attribution") == "mention_only" for x in mentions)
    contradictions = []
    if corroboration["professional_type"]:
        add(broker, "TEXT_PORTAL_PROFESSIONAL_TYPE", "listing_advertiser_type",
            str(row.get("listing_advertiser_type") or row.get("seller_type") or ""),
            family="portal_attribute", strength="MEDIA")
    registered_brand_contacts = _registered_brand_named_contacts(row)
    named_contact = _named_contact_conflict(row, ignore_contacts=registered_brand_contacts)
    contact_mismatch = bool(named_contact or _explicit_seller_contact_mismatch(
        row, ignore_contacts=registered_brand_contacts))
    if contact_mismatch:
        # A different contact blocks owner promotion. It also keeps a bare
        # registered-brand mention from becoming a broker identity by itself,
        # while a separate explicit brokerage signature remains decisive.
        if not any(item.get("rule_id") != "TEXT_REGISTERED_BRAND_SIGNATURE" for item in broker):
            owner_conflict = True
        add(weak, "TEXT_NAMED_CONTACT_MISMATCH", "description",
            "Contacto explícito distinto de las identidades confirmadas del publicador.",
            family="contact_identity", strength="BAJA")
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
    elif (owners or corroboration["eligible"]) and not contradictions and not ambiguous_brand and not broker and corroboration["registry_checked_no_match"] and corroboration["valid_in_scope"] and corroboration["description_complete"] and not corroboration["activity_unresolved"] and (
        not weak or (bool(owners) and all(x["rule_id"] == "TEXT_COMMERCIAL_CONTEXT"
                                         and NEUTRAL_VISIT_CTA.fullmatch(normalize_text(x["fragment"]))
                                         for x in weak))
    ):
        # Respect existing broker evidence beyond the three principal gates.
        # It can veto a new owner promotion, but cannot confirm ownership.
        legacy_broker = classify_obvious_broker(row)
        if legacy_broker and str(legacy_broker.get("state") or "").startswith("CORREDOR"):
            state = "INCIERTO"
            reason = "Señal comercial adicional del clasificador base; requiere revisión."
            add(weak, "TEXT_LEGACY_BROKER_VETO", "publisher", str(legacy_broker.get("reason") or "Señal comercial"),
                family="commercial_context", strength="BAJA")
        else:
            state = "DUEÑO_PROBABLE"
            if corroboration["eligible"]:
                add(owners, "TEXT_PORTAL_OWNER_CORROBORATED", "listing_advertiser_type",
                    "Propietario (atributo declarado en Yapo), identidad atribuible y registro sin coincidencia.",
                    family="portal_listing_attribute", strength="MEDIA", attribution="portal_listing_attribute")
                reason = "Tipo Propietario de Yapo, identidad del publicador atribuible, sin coincidencia en el registro ni señales comerciales observadas. No acredita titularidad ni un perfil de anuncio único."
            else:
                reason = "Declaración atribuible de venta propia, sin señal comercial contradictoria. No acredita titularidad."
    else:
        state = "INCIERTO"
        reason = "Evidencia insuficiente o contradictoria; requiere revisión del equipo comercial."
        if not corroboration["description_complete"]:
            reason = "Descripción incompleta o inconsistente; no se confirma candidato a propietario."
        elif corroboration["portal_owner_attribute"] and not corroboration["description_substantial"] and not owners:
            reason = "Atributo Propietario presente, pero descripción demasiado breve para evaluar señales comerciales."
    return {"state": state, "classification_state": state, "reason": reason, "classification_reason": reason,
            "source": "deterministic_text_rules", "text_analysis_mode": "RULES_ONLY",
            "broker_evidence": broker, "owner_evidence": owners,
            "owner_corroboration": corroboration,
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
