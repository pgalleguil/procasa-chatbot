"""Deterministic safeguards for outbound chatbot conversation behaviour."""
from __future__ import annotations

from .message_scope import office_messages

import re
import unicodedata


_PHONE_REQUEST = re.compile(
    r"(?:ind[ií]came|necesito|d[eé]jame|comparte|dame|p[aá]same|"
    r"(?:me\s+)?(?:puedes?|das?)\s+(?:(?:compartir|dar|pasar)\s+)?|cu[aá]l\s+es)"
    r".{0,80}(?:tu\s+)?(?:tel[eé]fono|n[uú]mero(?:\s+celular)?|celular|whatsapp|"
    r"n[uú]mero\s+de\s+contacto)",
    re.IGNORECASE | re.DOTALL,
)

_VISIT_INTENT_PATTERNS = (
    r"\b(?:quiero|quisiera|me\s+gustar[ií]a|me\s+encantar[ií]a)\s+(?:ver(?:la|lo|\s+la\s+(?:propiedad|casa)|\s+el\s+(?:inmueble|departamento|depto))|visitar(?:la|lo)?|conocer(?:la|lo))\b",
    r"\b(?:quiero|quisiera|me\s+gustar[ií]a|me\s+encantar[ií]a|me\s+interesa|necesito)\s+ir\s+(?:a\s+)?(?:verla|verlo|conocerla|conocerlo)\b",
    r"\b(?:me\s+interesa|quiero|quisiera|me\s+gustar[ií]a)\s+pasar\s+a\s+(?:verla|verlo|conocerla|conocerlo)\b",
    r"\b(?:se\s+puede|es\s+posible)\s+(?:visitar|ver(?:la|lo)?)\b",
    r"\b(?:cu[aá]ndo|qu[eé]\s+d[ií]a|a\s+qu[eé]\s+hora)\s+(?:la\s+puedo\s+ver|puedo\s+ir|se\s+puede\s+(?:visitar|ir\s+a\s+ver)|podemos\s+ir)\b",
    r"\b(?:puedo|podr[ií]a|me\s+acomoda)\s+ir\s+(?:a\s+)?(?:verla|verlo|conocerla|conocerlo)\b",
    r"\b(?:puedo|podr[ií]a)\s+ir\s+(?:ma[nñ]ana|hoy|el\s+(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo))\b",
    r"\b(?:quiero|quisiera|me\s+gustar[ií]a)\s+ir\s+(?:hoy|ma[nñ]ana|pasado\s+ma[nñ]ana|"
    r"el\s+(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo))\b",
    r"\b(?:tienen|hay)\s+(?:hora|horario|disponibilidad)\s+para\s+(?:verla|verlo|visitarla|visitarlo)\b",
    r"\b(?:tienen|hay)\s+disponibilidad\s+(?:para\s+)?(?:una\s+)?(?:visita|ir|verla|verlo)\b",
    r"\b(?:tienen|hay)\s+(?:(?:un|algun)\s+)?(?:horario|hora)\s+para\s+(?:ir\s+a\s+)?(?:verla|verlo|visitarla|visitarlo)\b",
    r"\b(?:agendemos|coordinemos)\b(?:.{0,40}\bvisita\b)?",
    r"\b(?:coordinar|agendar)\s+(?:una\s+)?visita\b",
    r"\b(?:podemos|podr[ií]amos|me\s+gustar[ií]a)\s+coordinar\b",
    r"\b(?:mejor|prefiero)\s+(?:el\s+)?(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo|"
    r"ma[nñ]ana|pasado\s+ma[nñ]ana)\b",
    r"\b(?:quiero|me\s+gustar[ií]a)\s+conocer\s+(?:la\s+(?:propiedad|casa)|el\s+(?:departamento|depto|inmueble))\b",
    r"\b(?:puedo|podr[ií]a|me\s+gustar[ií]a|quisiera)\s+pasar\s+a\s+conocer(?:la|lo|el|la)?\b",
    r"\b(?:puedo|podr[ií]a|quiero|me\s+gustar[ií]a|quisiera)\s+pasar\s+a\s+ver(?:la|lo|el|la)?\b",
    # Some real WhatsApp turns use the noun first and add urgency afterwards
    # (including the common voice-typing typo ``vista``).  Keep the temporal
    # qualifier mandatory so ordinary mentions such as ``visitas virtuales``
    # do not become a commercial visit intent.
    r"\b(?:visita|vista)\s+(?:hoy|ahora|ma[nñ]ana|pasado\s+ma[nñ]ana|"
    r"el\s+(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo))\b",
)
_VISIT_INTENT_RE = tuple(re.compile(pattern, re.IGNORECASE) for pattern in _VISIT_INTENT_PATTERNS)

_VISIT_ACCEPTANCE_RE = re.compile(
    r"^(?:s[ií]|claro|dale|por\s+supuesto|perfecto|ok|okay|ya|obvio|"
    r"me\s+encanta(?:r[ií]a)?|adelante|puedes|bueno|de\s+acuerdo)(?:[,.!\s].*)?$",
    re.IGNORECASE,
)
_VISIT_SHORT_ACCEPTANCE_RE = re.compile(
    r"^(?:s[ií]|claro|dale|por\s+supuesto|adelante|de\s+acuerdo|ok|okay)$",
    re.IGNORECASE,
)
_ALTERNATIVE_ACCEPTANCE_RE = re.compile(
    r"^(?:s[ií]|claro|dale|adelante|ok|okay|de\s+acuerdo)"
    r"(?:[,.!]?[\s]+)(?:mu[eé]strame|veamos|revisemos|busquemos)\s+"
    r"(?:otras?(?:\s+propiedades?)?|opciones?|alternativas?|propiedades?)\b",
    re.IGNORECASE,
)
_VISIT_DECLINE_RE = re.compile(
    r"^(?:no|no\s+gracias|prefiero\s+(?:d[aá]rselos|coordinar|hablar)|"
    r"no\s+quiero(?:\s+(?:dar|entregar))?|despu[eé]s(?!\s+(?:de|del|a|que)\b)|m[aá]s\s+adelante|"
    r"prefiero\s+dar(?:los|le)|mejor\s+con\s+el\s+ejecutivo)(?:[,.!\s].*)?$",
    re.IGNORECASE,
)

_VISIT_CONFIRMATION_INTENT_RE = re.compile(
    r"\b(?:me\s+interesa\s+(?:visitar|ver(?:la|lo)?|conocer(?:la|lo)?)|"
    r"ma[nñ]ana\s+(?:puedo|podr[ií]a)|"
    r"(?:hoy|ma[nñ]ana|pasado\s+ma[nñ]ana)\s+a\s+las?\s+\d{1,2}(?::\d{2})?|"
    r"(?:se\s+puede|es\s+posible)\s+(?:visitar|ver(?:la|lo)?)\s+"
    r"(?:hoy|ma[nñ]ana|pasado\s+ma[nñ]ana|el\s+\w+))\b",
    re.IGNORECASE,
)

_ALTERNATIVE_REQUEST_RE = re.compile(
    r"\b(?:algo\s+parecido|otras?|otra\s+propiedad|qu[eé]\s+m[aá]s\s+tienen|"
    r"mu[eé]strame\s+otras|mu[eé]strame\s+m[aá]s|busco\s+otra|tienen\s+algo\s+m[aá]s|"
    r"otra\s+comuna|cambiar\s+de\s+comuna)\b",
    re.IGNORECASE,
)
_PROPERTY_REJECTION_RE = re.compile(
    r"\b(?:no\s+me\s+gust(?:a|o|ó)|no\s+me\s+sirve|no\s+me\s+acomoda|"
    r"est[aá]\s+muy\s+(?:cara|caro|pequeñ[ao]|grande)|es\s+muy\s+pequeñ[ao]|"
    r"esa\s+comuna\s+no|no\s+me\s+interesa)\b",
    re.IGNORECASE,
)
_OTHER_PROPERTY_REFERENCE_RE = re.compile(
    r"(?:\b(?:vi|mir[eé]|conoc[ií]|revis[eé]|habl[eé]|visit[eé])\s+"
    r"(?:a\s+)?(?:otro|otra|uno|una)\b|"
    r"\b(?:otro|otra)\b.{0,45}\b(?:ayer|corredor|publicaci[oó]n|aviso|propiedad)\b|"
    r"\b(?:el|la)\s+que\s+vi\b)",
    re.IGNORECASE,
)
_EXPLICIT_SEARCH_REQUEST_RE = re.compile(
    r"\b(?:busco|estoy\s+buscando|quiero\s+buscar|necesito\s+buscar|"
    r"mu[eé]strame|ens[eé]ñame|dame\s+opciones?|quiero\s+ver\s+opciones?|"
    r"algo\s+parecido|otra\s+propiedad|otras?\s+opciones?|"
    r"cambiar\s+de\s+comuna|mejor\s+(?:en|por)\b|"
    r"hasta\b.{0,40}\b(?:uf|pesos?|\$|mil)\b)"
    r"|\b(?:quiero|necesito)\s+(?:una|un)\s+"
    r"(?:casa|casas|departamento|departamentos|depto|oficina|local|parcela|terreno)\b",
    re.IGNORECASE,
)
_NEGATED_SEARCH_REQUEST_RE = re.compile(
    r"\b(?:no|nunca|jam[aá]s)\s+(?:quiero|quisiera|necesito|busco|deseo|"
    r"prefiero|pienso|pretendo)\b.{0,75}\b(?:buscar|buscando|mostrar|"
    r"ver\s+opciones|encontrar|otra\s+propiedad|otras?\s+opciones|"
    r"alternativas?|otra\s+comuna|otras\s+comunas)\b",
    re.IGNORECASE,
)

_UNCONFIRMED_VISIT_RE = re.compile(
    r"(?:\b(?:tu\s+)?visita\s+(?:qued[oó]|est[aá])\s+(?:agendada|confirmada|reservada)\b|"
    r"\bvisita\s+(?:agendada|confirmada|reservada|est[aá]\s+confirmada)\b|"
    r"\b(?:te\s+esperamos|te\s+agend[eé]|est[aá]\s+reservad[oa]\s+para\s+ti|"
    r"ya\s+qued[oó]\s+reservad[oa]|listo,?\s+quedamos)\b|"
    r"\b(?:tenemos|hay|existe)\s+disponibilidad\b.{0,70}\b(?:hoy|ma[nñ]ana|pasado\s+ma[nñ]ana|"
    r"lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo|\d{1,2}\s*:\s*\d{2})\b|"
    r"\b(?:tenemos|hay)\s+(?:horarios?|horas?)\s+disponibles?\b.{0,50}\b(?:hoy|ma[nñ]ana|"
    r"pasado\s+ma[nñ]ana|esa\s+ma[nñ]ana|lunes|martes|mi[eé]rcoles|jueves|viernes|"
    r"s[aá]bado|domingo)\b|"
    r"\b(?:podemos\s+recibirte|te\s+puedo\s+recibir)\b.{0,50}\b(?:hoy|ma[nñ]ana|"
    r"lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo|\d{1,2}\s*:\s*\d{2})\b|"
    r"\bhorario\s+confirmado\b)",
    re.IGNORECASE,
)

_PHONE_TARGET_RE = re.compile(
    r"(?:tel[eé]fono|celular|whatsapp|n[uú]mero\s+(?:de\s+)?contacto|n[uú]mero\s+celular)",
    re.IGNORECASE,
)

_VISIT_DAY_RE = re.compile(
    r"\b(?:hoy|ma[nñ]ana|pasado\s+ma[nñ]ana|este\s+fin\s+de\s+semana|fin\s+de\s+semana|"
    r"lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo|"
    r"\d{1,2}\s*(?:de\s+)?(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|"
    r"septiembre|octubre|noviembre|diciembre)|\d{1,2}[/-]\d{1,2})\b",
    re.IGNORECASE,
)
_VISIT_TIME_RE = re.compile(
    r"\b(?:a\s+las?\s+\d{1,2}(?::\d{2})?|entre\s+\d{1,2}(?::\d{2})?\s+y\s+\d{1,2}(?::\d{2})?|"
    r"de\s+\d{1,2}(?::\d{2})?\s+a\s+\d{1,2}(?::\d{2})?|"
    r"\d{1,2}(?::\d{2})?\s*(?:am|pm|hrs?|horas))\b",
    re.IGNORECASE,
)
_VISIT_DAYPART_RE = re.compile(
    r"\b(?:en|por)\s+la\s+(?:ma[nñ]ana|tarde|noche)\b|"
    r"\b(?:ma[nñ]ana|tarde|noche|despu[eé]s\s+de\s+(?:almuerzo|la\s+comida))\b",
    re.IGNORECASE,
)
_VISIT_QUESTION_RE = re.compile(
    r"(?:qu[eé]\s+d[ií]a|rango\s+horario|a\s+qu[eé]\s+hora|cu[aá]ndo).*"
    r"(?:visita|ir|ver|coordinar|agendar)|"
    r"(?:horario|hora)\s+(?:te\s+)?acomoda|"
    r"(?:coordinar|agendar)\s+(?:una\s+)?visita|"
    r"(?:te\s+)?gustar[ií]a\s+(?:coordinar|agendar|visitar)",
    re.IGNORECASE,
)
_DETAIL_REQUEST_RE = re.compile(
    r"\b(?:detalle|detallado|ficha|completo|completa|expl[ií]came\s+todo|"
    r"informaci[oó]n\s+completa)\b",
    re.IGNORECASE,
)

_SPECIFIC_PROPERTY_FIELD_RE = re.compile(
    r"\b(?:mascot(?:a|as)|orientaci[oó]n|estacionamiento(?:s)?|bodega(?:s)?|"
    r"dormitorio(?:s)?|ba[nñ]o(?:s)?|superficie|metros|m2|direcci[oó]n|"
    r"gastos?\s+comunes|antig[uü]edad|piso|terraza|patio|fotos?)\b",
    re.IGNORECASE,
)


_COMMERCIAL_REACTIVATION_RE = re.compile(
    r"\b(?:quiero|quisiera|me\s+interesa|me\s+gustaria|estoy\s+interesad[oa])"
    r".{0,90}\b(?:comprar|arrendar|alquilar|visitar|verla|verlo|coordinar|agendar|"
    r"avanzar|retomar|seguir|continuar|reservar)\b|"
    r"\b(?:retomemos|sigamos|continuemos|avancemos)\b|"
    r"\b(?:sigue|aun|todavia)\s+(?:esta\s+)?disponible\b",
    re.IGNORECASE,
)


def _normalize_text(text: str) -> str:
    value = unicodedata.normalize("NFKD", str(text or ""))
    value = "".join(char for char in value if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", value.casefold()).strip()


def is_explicit_commercial_reactivation(message: str) -> bool:
    """Require a clear renewed purchase, rental, availability, or visit signal."""
    normalized = _normalize_text(message)
    if not normalized:
        return False
    if re.search(r"\b(?:no|nunca|ya\s+no)\b.{0,55}\b(?:interesa|comprar|arrendar|visitar|coordinar|agendar)\b", normalized):
        return False
    return is_explicit_visit_intent(message) or bool(_COMMERCIAL_REACTIVATION_RE.search(normalized))


def is_specific_property_question(message: str) -> bool:
    """Return whether the current turn asks for one property field.

    A request such as ``"¿la ficha dice si acepta mascotas?"`` must be
    answered at field level.  It must not be widened into the legacy full-ficha
    renderer merely because the word ``ficha`` appears in the message.
    """
    text = str(message or "")
    normalized = _normalize_text(text)
    if not normalized or not _SPECIFIC_PROPERTY_FIELD_RE.search(normalized):
        return False
    return "?" in text or bool(re.search(
        r"\b(?:tiene|hay|acepta|admite|permite|indica|dice|cu[aá]l|cu[aá]nto|"
        r"qu[eé]|incluye|cuenta|sabe|informaci[oó]n)\b",
        normalized,
    ))


def extract_visit_preference(message: str, *, visit_context: bool = False) -> str | None:
    """Extract a client-provided visit day/time without inventing availability.

    ``visit_context`` allows short replies such as ``"jueves a las 17"`` to be
    understood when the previous bot turn was already about a visit.  The
    returned value is only a preference; it never means that the visit is
    confirmed.
    """
    normalized = _normalize_text(message)
    if not normalized:
        return None
    from .price_drop_campaign_classifier import has_declined_visit_preference
    if has_declined_visit_preference(message):
        return None
    # Historical references are not current scheduling preferences.  Resume
    # extraction only when the same turn also contains a new scheduling cue.
    historical_visit = re.search(
        r"\b(?:ya\s+visite|cuando\s+fui\s+a\s+verla|la\s+visita\s+.*\bfue|"
        r"el\s+mes\s+pasado|la\s+semana\s+pasada)\b",
        normalized,
    )
    if historical_visit and not re.search(
        r"\b(?:ahora|hoy|ma[nñ]ana|podr[ií]a|puedo|quiero|quisiera|"
        r"me\s+gustar[ií]a|prefiero|mejor|coordinar|agendar)\b",
        normalized[historical_visit.end():],
    ):
        return None
    # When a client explicitly replaces an earlier option, extract only the
    # replacement clause.  Otherwise a sentence such as "el jueves se me
    # complica; podría ser el domingo" incorrectly preserves the obsolete
    # day and routes the stale preference downstream.
    replacement_markers = list(re.finditer(
        r"\b(?:mejor|finalmente|al\s+final|en\s+vez\s+de|se\s+me\s+complica|no\s+puedo)\b",
        normalized,
    ))
    preference_text = normalized[replacement_markers[-1].start():] if replacement_markers else normalized
    if (re.search(r"\b(?:de )?lunes a viernes\b", preference_text)
            and re.search(r"\bcualquier horario\b", preference_text)
            and not re.search(r"\b(?:no|excepto|menos|solo esta semana)\b", preference_text)
            and (visit_context or is_explicit_visit_intent(normalized))):
        return "lunes a viernes, cualquier horario"
    day = _VISIT_DAY_RE.search(preference_text)
    time = _VISIT_TIME_RE.search(preference_text)
    daypart = _VISIT_DAYPART_RE.search(preference_text)
    if not (day or time or daypart):
        return None
    if not visit_context and not is_explicit_visit_intent(normalized):
        return None

    parts = []
    for match in (day, time, daypart):
        if match:
            value = match.group(0).strip()
            if value not in parts:
                parts.append(value)
    return " ".join(parts) or None


def build_visit_progress_question(
    operation: str | None,
    *,
    financing_status: str | None = None,
    rental_docs_readiness: str | None = None,
) -> str:
    """Choose the next useful qualification question after visit timing."""
    operation_key = _normalize_text(operation)
    if operation_key in {"venta", "comprar", "compra"} and not financing_status:
        return (
            "Para que el ejecutivo pueda orientarte mejor, ¿cuentas con un crédito "
            "preaprobado, comprarías al contado o necesitas asesoría de financiamiento?"
        )
    if operation_key in {"arriendo", "arrendar", "alquilar", "alquiler"} and not rental_docs_readiness:
        return (
            "Para preparar mejor la visita, ¿ya tienes lista la documentación para el "
            "arriendo o necesitas orientación sobre los antecedentes?"
        )
    if not operation_key:
        return "Para orientar mejor la visita, ¿la propiedad la estás evaluando para compra o arriendo?"
    return "¿Hay alguna característica de la propiedad que te gustaría revisar especialmente durante la visita?"


def replace_repeated_visit_question(
    response: str,
    *,
    visit_preference: str | None,
    next_question: str | None = None,
) -> str:
    """Remove a repeated scheduling question after the client gave a preference."""
    if not visit_preference or not response:
        return response
    sentences = re.split(r"(?<=[.!?])\s+|\n+", str(response).strip())
    removed = False
    retained = []
    for sentence in sentences:
        normalized = _normalize_text(sentence)
        if "?" in sentence and _VISIT_QUESTION_RE.search(normalized):
            removed = True
            continue
        retained.append(sentence.strip())
    if not removed:
        return response
    result = "\n".join(item for item in retained if item).strip()
    if next_question and _normalize_text(next_question) not in _normalize_text(result):
        result = f"{result}\n\n{next_question}".strip()
    return result


def is_explicit_visit_intent(message: str) -> bool:
    """Detect operational visit intent without treating generic interest as a visit."""
    from .visit_intent_signal import explicit_visit_request
    normalized = _normalize_text(message)
    if not normalized:
        return False
    from .price_drop_campaign_classifier import has_declined_visit_preference
    if has_declined_visit_preference(message):
        return False
    # Restrict fuzzy tolerance to a few high-value operational typos.  This
    # does not turn general matching into an unrestricted spell corrector.
    normalized = re.sub(r"\bkiero\b", "quiero", normalized)
    normalized = re.sub(r"\bvisistar(la|lo)?\b", r"visitar\1", normalized)
    normalized = re.sub(r"\bse\s+pued\b", "se puede", normalized)
    if re.search(
        r"\b(?:no|nunca|jamas)\s+(?:quiero|puedo|podria|quisiera|"
        r"me\s+gustaria|me\s+encantaria)\b.{0,45}\b(?:visitar(?:la|lo)?|"
        r"verla|verlo|ir|conocer(?:la|lo)?)\b",
        normalized,
    ):
        return False
    if re.search(
        r"\b(?:ya\s+visite|cuando\s+fui\s+a\s+verla|la\s+visita\s+.*\bfue|"
        r"el\s+mes\s+pasado|la\s+semana\s+pasada)\b",
        normalized,
    ) and not re.search(
        r"\b(?:ahora|hoy|manana|podria|puedo|quiero|quisiera|"
        r"me\s+gustaria|prefiero|mejor|coordinar|agendar)\b",
        normalized,
    ):
        return False
    return explicit_visit_request(message) or bool(any(pattern.search(normalized) for pattern in _VISIT_INTENT_RE))



def is_visit_offer_question(response: str) -> bool:
    """Only an actual question proposing a visit may open a visit-confirmation turn.

    A property sheet can say 'baño de visitas' without inviting the lead to
    schedule anything; keyword matching against the entire answer is unsafe.
    """
    text = _normalize_text(response)
    for question in re.findall(r"[^?¿]*\?", text):
        if re.search(r"\b(?:te\s+gustaria|quieres|quisieras|te\s+interesaria|"
                     r"te\s+acomodaria|que\s+dia|cuando|a\s+que\s+hora)\b", question):
            if re.search(r"\b(?:visitar(?:la|lo)?|agendar|coordinar|"
                         r"ir\s+a\s+ver(?:la|lo)?|pasar\s+a\s+ver(?:la|lo)?|"
                         r"conocer(?:la|lo)?\s+en\s+persona)\b", question):
                return True
    return False


def is_visit_confirmation(message: str) -> bool:
    """Accept only semantic visit intent for a pending visit question.

    A link is property context, not consent.  URLs are removed before the
    semantic check so a token such as ``"ya"`` inside ``yapo.cl`` cannot be
    mistaken for an affirmative reply.
    """
    normalized = _normalize_text(message)
    if not normalized:
        return False
    without_urls = re.sub(r"(?:https?://|www\.)\S+", " ", normalized)
    without_urls = re.sub(r"\s+", " ", without_urls).strip()
    if not without_urls:
        return False
    return bool(
        _VISIT_SHORT_ACCEPTANCE_RE.fullmatch(without_urls)
        or is_explicit_visit_intent(without_urls)
        or _VISIT_CONFIRMATION_INTENT_RE.search(without_urls)
    )


def should_offer_visit_data(
    message: str,
    llm_intent: str | None = None,
    *,
    pending_visit_confirmation: bool = False,
    visit_data_state: dict | None = None,
    property_id: str | None = None,
) -> bool:
    """Return whether optional visit-data enrichment may be offered this turn.

    A broad LLM ``agendar_visita`` classification is intentionally insufficient;
    it must be supported by an operational phrase or a pending affirmative reply.
    """
    state = visit_data_state or {}
    same_property = not state.get("property_id") or not property_id or str(state.get("property_id")) == str(property_id)
    if same_property and (state.get("status") in {"declined", "completed"} or state.get("accepted_at")):
        return False
    normalized = _normalize_text(message)
    explicit = is_explicit_visit_intent(normalized)
    affirmative = bool(
        pending_visit_confirmation
        and _VISIT_SHORT_ACCEPTANCE_RE.fullmatch(normalized)
    )
    return bool(explicit or affirmative)


def classify_visit_data_reply(message: str, *, offer_pending: bool) -> str:
    """Classify a response to the optional data offer as accept/decline/unknown."""
    normalized = _normalize_text(message)
    # An explicit refusal to share personal data is a durable privacy
    # preference even when the optional enrichment offer was not the
    # immediately preceding turn.  Remembering it prevents a later visit
    # flow from offering the same fields again.
    if (
        _VISIT_DECLINE_RE.match(normalized)
        and re.search(r"\b(?:rut|correo|email|datos|tel[eé]fono|telefono)\b", normalized)
    ):
        return "declined"
    if not offer_pending:
        return "none"
    if re.search(r"\b(?:gracias|muchas\s+gracias|quedo\s+atento|ya\s+me\s+llamaron)\b", normalized):
        return "unknown"
    if _VISIT_DECLINE_RE.match(normalized):
        return "declined"
    if _VISIT_ACCEPTANCE_RE.match(normalized):
        return "accepted"
    return "unknown"


def visit_data_fields_missing(state: dict, prospecto: dict | None = None) -> list[str]:
    """Return allowed visit fields in the requested order, excluding captured ones."""
    prospecto = prospecto or {}
    captured = set(state.get("captured_fields") or [])
    return [
        field for field in ("nombre", "rut", "email")
        if field not in captured and not prospecto.get(field)
    ]


def build_visit_data_prompt(field: str) -> str:
    prompts = {
        "nombre": "Si quieres, puedo dejar adelantados tus datos para que el ejecutivo encargado coordine la visita más rápido. Es opcional y la visita la coordina el ejecutivo. ¿Me compartes tu nombre completo?",
        "rut": "Gracias. Para dejar el dato adelantado al ejecutivo, ¿me compartes tu RUT? Es opcional; si prefieres, puedes entregárselo directamente al ejecutivo.",
        "email": "Gracias. ¿Me compartes tu correo electrónico para dejarlo adelantado al ejecutivo? Es opcional y puedes entregárselo directamente a él si prefieres.",
    }
    return prompts.get(field, "El ejecutivo podrá coordinar la visita directamente contigo.")


def visit_data_declined_response() -> str:
    return "Está bien. Dejé registrado tu interés y el ejecutivo podrá coordinar la visita directamente contigo."


def alternative_requested(message: str) -> bool:
    from .price_drop_campaign_classifier import has_alternative_request
    return has_alternative_request(message)


def suppress_negated_call_intent(intent: str, message: str) -> str:
    """A model label cannot turn a negative call preference into a call request."""
    if intent != "contacto_directo":
        return intent
    from .price_drop_campaign_classifier import has_do_not_call_preference
    return "consulta_general" if has_do_not_call_preference(message) else intent


def property_rejected(message: str) -> bool:
    normalized = _normalize_text(message)
    if _OTHER_PROPERTY_REFERENCE_RE.search(normalized):
        return False
    from .price_drop_campaign_classifier import has_declined_visit_preference
    if has_declined_visit_preference(message) or alternative_requested(message):
        return False
    # A scoped refusal of a visit or the property followed by a factual
    # question remains an active conversation and should not launch an
    # unsolicited alternative-property search.
    if _SPECIFIC_PROPERTY_FIELD_RE.search(normalized):
        return False
    if "?" in str(message or "") and re.search(
        r"\b(?:cu[aá]nto|cu[aá]l|c[oó]mo|qu[eé]|gastos?|precio|disponible|"
        r"caracter[ií]sticas|bodega|estacionamiento|negociable|superficie)\b",
        normalized,
    ):
        return False
    return bool(_PROPERTY_REJECTION_RE.search(normalized))


def alternative_offer_accepted(message: str, *, offer_pending: bool) -> bool:
    if not offer_pending:
        return False
    normalized = _normalize_text(message)
    if normalized in {"si", "claro", "dale", "adelante", "ok", "okay", "de acuerdo"}:
        return True
    return bool(_ALTERNATIVE_ACCEPTANCE_RE.fullmatch(normalized))


def is_explicit_property_search_request(message: str) -> bool:
    """Allow RAG criteria updates only for explicit search/criteria turns."""
    normalized = _normalize_text(message)
    if not normalized:
        return False
    # A narrative reference to another listing is context, not a new search.
    # Require a current search verb before allowing it to mutate RAG criteria.
    if _OTHER_PROPERTY_REFERENCE_RE.search(normalized) and not re.search(
        r"\b(?:busco|estoy\s+buscando|quiero\s+buscar|necesito\s+buscar|"
        r"mu[eé]strame|ens[eé]name|dame\s+opciones?|quiero\s+ver\s+opciones?)\b",
        normalized,
    ):
        return False
    if alternative_requested(message):
        return True
    clauses = re.split(r"\b(?:pero|sin embargo|no obstante|aunque|sino)\b|[,;.!?]+", normalized)
    return any(
        _EXPLICIT_SEARCH_REQUEST_RE.search(clause)
        and not _NEGATED_SEARCH_REQUEST_RE.search(clause)
        for clause in clauses
    )


def is_actionable_customer_message(message: str) -> bool:
    """Keep a valid answer when a duplicate guard sees a new customer question."""
    normalized = _normalize_text(message)
    if not normalized:
        return False
    return bool(
        "?" in str(message)
        or re.search(
            r"\b(?:cu[aá]nto|cu[aá]l|c[oó]mo|d[oó]nde|qu[eé]|puedo|podr[ií]a|"
            r"disponible|precio|gastos?|visita|coordinar|agendar|otro\s+d[ií]a|"
            r"empezar|iniciar|informaci[oó]n|monto|garant[ií]a|document(?:o|os)?|"
            r"requisit(?:o|os)?|complementar|cr[eé]dito|hipotecario|financiamiento|"
            r"corredor(?:a)?|me\s+interesa|estoy\s+interesad[oa]|mascota|orientaci[oó]n|estacionamiento|bodega|"
            r"contado|pie|arrendar|arriendo|comprar|compra)\b",
            normalized,
        )
    )


def enforce_whatsapp_response_length(response: str, request: str = "", *, max_chars: int = 1200) -> str:
    """Keep ordinary WhatsApp answers bounded without cutting a sentence in half."""
    text = str(response or "").strip()
    if len(text) <= max_chars or _DETAIL_REQUEST_RE.search(_normalize_text(request)):
        return text
    parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", text) if part.strip()]
    retained = []
    current_len = 0
    for part in parts:
        next_len = current_len + len(part) + (2 if retained else 0)
        if next_len > max_chars:
            break
        retained.append(part)
        current_len = next_len
    # Do not perform a raw character cut. If an individual sentence itself is
    # too long, preserve it for the validator/log rather than corrupting text.
    return "\n\n".join(retained) if retained else text


def alternative_offer_declined(message: str, *, offer_pending: bool) -> bool:
    if not offer_pending:
        return False
    normalized = _normalize_text(message)
    return bool(_VISIT_DECLINE_RE.fullmatch(normalized))


def filter_relaxation_accepted(message: str, *, offer_pending: bool) -> bool:
    if not offer_pending:
        return False
    normalized = _normalize_text(message)
    return bool(re.match(r"^(?:si|claro|dale|adelante|ok|bueno)\b", normalized)
                or re.search(r"\b(?:ampl[ií]a|ampliar|flexibiliza)\b", normalized))


def outbound_unconfirmed_visit_claim(text: str) -> bool:
    # Evaluate each sentence independently. A safe sentence must never
    # absolve a prohibited claim in another sentence of the same response.
    segments = re.split(r"(?<=[.!?])\s+|;\s*", str(text or "").strip())
    for segment in segments:
        normalized = _normalize_text(segment)
        if not normalized:
            continue
        # This is a bounded safe construction: it delegates the availability
        # check to the executive. It must not suppress a second claim in the
        # same sentence.
        safe_future_check = re.search(
            r"\b(?:el\s+)?ejecutivo\s+confirmara\s+si\s+existe\s+disponibilidad\b",
            normalized,
        )
        if safe_future_check and not re.search(
            r"\b(?:te\s+agend[eé]|agendada|confirmada|reservad[oa]|"
            r"tenemos\s+disponibilidad|hay\s+disponibilidad|podemos\s+recibirte)\b",
            normalized[safe_future_check.end():],
        ):
            continue
        if _UNCONFIRMED_VISIT_RE.search(normalized):
            return True
    return False


def safe_visit_claim_free_response(original: str) -> str:
    """Replace unsupported booking claims while retaining a useful response."""
    text = str(original or "").strip()
    sentences = re.split(r"(?<=[.!?])\s+", text)
    retained = [sentence for sentence in sentences if not outbound_unconfirmed_visit_claim(sentence)]
    useful = " ".join(retained).strip()
    suffix = "Registré tu interés; el ejecutivo confirmará la disponibilidad y coordinará el horario contigo."
    return f"{useful} {suffix}".strip() if useful else suffix


def normalize_response(text: str) -> str:
    value = _normalize_text(text)
    return re.sub(r"[^a-z0-9@.]+", " ", value).strip()


def is_substantial_duplicate(candidate: str, previous: list[str] | tuple[str, ...]) -> bool:
    """Deterministic duplicate guard for recent bot messages."""
    current = normalize_response(candidate)
    if not current:
        return False
    return any(current == normalize_response(item) for item in previous if item)


def duplicate_response_fallback(original: str) -> str:
    """Return a neutral fallback without inventing a visit handoff."""
    if outbound_phone_request(original):
        return safe_phone_free_response(original)
    normalized = _normalize_text(original)
    if re.search(r"\b(?:rut|correo|email|nombre|datos)\b", normalized):
        return "Ya registré lo que me indicaste. ¿Qué otra información necesitas?"
    if re.search(r"\b(?:visita|verla|verlo|coordinar|agendar)\b", normalized):
        return "Ya registré tu interés. El ejecutivo confirmará la coordinación contigo."
    return "Gracias, sigo atento a tu consulta."


def extract_spontaneous_lead_signals(message: str, operation: str | None = None) -> dict:
    """Extract only high-confidence analytics signals already volunteered by the client."""
    normalized = _normalize_text(message)
    result = {}
    if re.search(r"\b(?:reci[eé]n\s+(?:empec[eé]|comenc[eé])|acabo\s+de\s+empezar)\b", normalized):
        result["search_duration_bucket"] = "just_started"
    elif re.search(r"\b(?:hace|llevo)\s+(?:menos\s+de\s+)?(?:un\s+mes|1\s+mes)\b", normalized):
        result["search_duration_bucket"] = "lt_1_month"
    elif re.search(r"\b(?:[12]\s*(?:a|-|y)\s*3|dos\s+a\s+tres)\s+mes(?:es)?\b", normalized):
        result["search_duration_bucket"] = "1_3_months"
    elif re.search(r"\b(?:[3-5]\s*(?:a|-|y)\s*6|tres\s+a\s+seis|cuatro|cinco|seis)\s+mes(?:es)?\b", normalized):
        result["search_duration_bucket"] = "3_6_months"
    elif re.search(r"\b(?:m[aá]s\s+de\s+6|llevo\s+(?:varios|muchos)|m[aá]s\s+de\s+seis)\s+mes(?:es)?\b", normalized):
        result["search_duration_bucket"] = "gt_6_months"

    explicit_operation = _normalize_text(operation or "")
    if not explicit_operation:
        if re.search(r"\b(?:comprar|compra|venta|vender)\b", normalized):
            explicit_operation = "venta"
        elif re.search(r"\b(?:arrendar|arriendo|alquilar|alquiler)\b", normalized):
            explicit_operation = "arriendo"

    if explicit_operation in {"venta", "comprar", "compra"} and re.search(r"\b(?:cr[eé]dito\s+(?:pre\s*)?aprobado|pre\s*aprobado)\b", normalized):
        result["financing_status"] = "preapproved"
    elif explicit_operation in {"venta", "comprar", "compra"} and (re.search(r"\bcr[eé]dito\b.{0,35}\b(?:evaluaci[oó]n|revisando|en\s+proceso)\b", normalized) or re.search(r"\b(?:evaluando|revisando)\b.{0,25}\bcr[eé]dito\b", normalized)):
        result["financing_status"] = "under_evaluation"
    elif explicit_operation in {"venta", "comprar", "compra"} and re.search(r"\b(?:necesito|tengo\s+que|debo)\b.{0,25}\b(?:pedir|gestionar|conseguir)\b.{0,20}\bcr[eé]dito\b", normalized):
        result["financing_status"] = "needs_financing"
    elif explicit_operation in {"venta", "comprar", "compra"} and re.search(r"\b(?:al\s+contado|contado|efectivo)\b", normalized):
        result["financing_status"] = "cash"

    if explicit_operation in {"arriendo", "arrendar", "alquilar", "alquiler"} and re.search(r"\b(?:tengo|ya\s+tengo)\b.{0,35}\b(?:todos?\s+los\s+)?(?:documentos|papeles|antecedentes)\b", normalized):
        result["rental_docs_readiness"] = "ready"
    elif explicit_operation in {"arriendo", "arrendar", "alquilar", "alquiler"} and re.search(r"\b(?:me\s+faltan|tengo\s+algunos|parcialmente)\b.{0,35}\b(?:documentos|papeles|antecedentes)\b", normalized):
        result["rental_docs_readiness"] = "partially_ready"
    elif explicit_operation in {"arriendo", "arrendar", "alquilar", "alquiler"} and re.search(r"\b(?:no\s+tengo|me\s+faltan\s+todos)\b.{0,35}\b(?:documentos|papeles|antecedentes)\b", normalized):
        result["rental_docs_readiness"] = "not_ready"
    return result


def outbound_phone_request(text: str) -> bool:
    """True only for an explicit request, never for ordinary contact mentions."""
    # Covers requests such as “para coordinar necesito tu número” and “envíame
    # el celular”, while leaving executive/property contact references intact.
    request_context = re.compile(
        r"\b(?:necesito|requiero|dame|env[ií]ame|m[aá]ndame|comparte|ind[ií]came|"
        r"p[aá]same|deja(?:me)?|puedes?\s+(?:darme|compartir)|cu[aá]l\s+es)\b"
        r".{0,90}\b(?:tel[eé]fono|celular|whatsapp|n[uú]mero\s+(?:de\s+)?contacto|"
        r"n[uú]mero\s+celular)\b",
        re.IGNORECASE | re.DOTALL,
    )

    segments = re.split(r"(?<=[.!?])\s+|;\s*", str(text or "").strip())
    for segment in segments:
        normalized = _normalize_text(segment)
        if not normalized:
            continue
        # A negative mention is safe only when that same clause does not also
        # contain a later request. This prevents mixed messages from bypassing
        # the guard through a global exception.
        negative = re.match(
            r"^no\s+(?:necesito|quiero|hace\s+falta)\b.*?"
            r"(?:tel[eé]fono|n[uú]mero|celular|whatsapp)\b\s*",
            normalized,
            re.IGNORECASE,
        )
        if negative:
            remainder = normalized[negative.end():]
            if not (_PHONE_REQUEST.search(remainder) or request_context.search(remainder)):
                continue
        if _PHONE_REQUEST.search(normalized) or request_context.search(normalized):
            return True
    return False


def safe_phone_free_response(original: str) -> str:
    """Remove the prohibited request while retaining any useful answer text."""
    parts = re.split(r"(?<=[.!?])\s+", str(original or "").strip())
    retained = [part for part in parts if not outbound_phone_request(part)]
    useful = " ".join(retained).strip()
    follow_up = "¿Qué día o rango horario te acomoda más?"
    if not useful:
        return f"Para avanzar con la coordinación, {follow_up[0].lower()}{follow_up[1:]}"
    if "?" in useful:
        return useful
    return f"{useful} {follow_up}"


def nudge_eligibility(lead: dict) -> dict:
    """Return a decision plus auditable reason without relying on response text."""
    status = str(lead.get("conversation_status") or "")
    stage = str(lead.get("stage") or lead.get("pipeline_stage") or "").upper()
    last_intent = str(lead.get("last_intent") or "").upper()
    pending = lead.get("pending_response") or {}
    if status == "BLOCKED_EXTERNAL_BROKER":
        return {"eligible": False, "reason": "blocked_external_broker", "evidence": status, "state": status}
    if status in {"STOPPED_BY_CLIENT", "CLOSED", "HUMAN_HANDOFF"}:
        return {"eligible": False, "reason": "conversation_status", "evidence": status, "state": status}
    if stage in {"ARCHIVED", "REJECTED", "CLOSED_LOST", "CLOSED_WON", "VISIT_DONE", "VISIT_SCHEDULED"}:
        return {"eligible": False, "reason": "terminal_stage", "evidence": stage, "state": stage}
    # Intent, an executive assignment and an alert are not proof that a person
    # has taken over.  Only a canonical status/timestamp stops the nudge.
    takeover_at = lead.get("human_takeover_at") or (lead.get("lifecycle") or {}).get("human_takeover_at")
    if takeover_at:
        return {"eligible": False, "reason": "human_takeover_confirmed", "evidence": takeover_at, "state": "human_handoff"}
    if lead.get("bot_pausado") or lead.get("delivery_unknown_pending"):
        return {"eligible": False, "reason": "manual_pause_or_delivery_unknown", "evidence": True, "state": status}
    messages = office_messages(lead.get("messages"))
    last_message = messages[-1] if messages else {}
    if last_message.get("role") == "assistant" and last_message.get("tipo") in {
        "rechazo_corredor", "cierre_conversacion", "despedida",
    }:
        return {"eligible": False, "reason": "terminal_bot_message", "evidence": last_message.get("tipo"), "state": status}
    return {"eligible": True, "reason": "eligible", "evidence": None, "state": status or stage}
