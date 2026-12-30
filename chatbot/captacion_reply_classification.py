"""Read-only first-contact review and reply triage. No outbound messages."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

LABELS = {
    "OPT_OUT": "No contactar",
    "BROKER": "Corredor",
    "UNAVAILABLE": "Propiedad no disponible",
    "NOT_INTERESTED": "No interesado",
    "OPPORTUNITY": "Oportunidad calificada",
    "INITIAL_INTEREST": "Interés inicial",
    "INFO": "Consulta / interés",
    "WRONG_CONTACT": "Contacto equivocado",
    "REPRESENTED": "Ya tiene corredor",
    "CONTACT_LATER": "Interés aplazado",
    "OWNER_AVAILABLE": "Propietario / disponible",
    "REVIEW": "Revisar respuesta",
    "NO_SIGNAL": "Cortesía / acuse de recibo",
}

def normalize(text):
    return "".join(c for c in unicodedata.normalize("NFKD", str(text or "").lower())
                   if not unicodedata.combining(c)).strip()

def _neutral_ack(s):
    # Entire message only: never hide a substantive clause or a yes/no answer.
    return bool(re.fullmatch(
        r"(?:hola|buenos dias|buenas tardes|buenas noches|ok(?:ay)?|oki|vale|perfecto|entendido|de acuerdo|listo|saludos|muchas gracias|gracias(?: por (?:preguntar|escribir|contactar|avisar|la informacion|el aviso|su mensaje|tu mensaje))?)(?:[ ,.!]+(?:gracias|muchas gracias|saludos|perfecto))*[,.! ]*[\U0001f44d\U0001f44c]*",
        s.strip()))

def _self_selling(s):
    if re.search(r"\bno (?:estamos |estoy )?(?:vendiendo|vendo|vendemos)\b",s):
        return False
    return bool(re.search(r"\b(?:por (?:el momento|ahora) .{0,35})?(?:estamos |estoy )?(?:vendiendo|vendo|vendemos|arrendando|arriendo|arrendamos) (?:la propiedad )?sin (?:un[a]? )?corredor(?:a)?\b|\b(?:prefiero|preferimos|quiero|queremos|estoy|estamos) (?:vender|arrendar|vendiendo|arrendando)(?:la|lo)? (?:por (?:mi|nuestra) cuenta|sin (?:un[a]? )?corredor(?:a)?|yo|nosotros|directamente)\b|\b(?:vendo|vendemos|arriendo|arrendamos) (?:por (?:mi|nuestra) cuenta|yo|nosotros)\b",s))

def _non_owner(s):
    if re.search(r"\b(?:mi (?:mama|madre|papa|padre|hermana|hermano|esposa|esposo|tia|tio|hija|hijo)|otra persona) es (?:el |la )?(?:duen[oa]|propietari[oa])\b",s):return True
    return bool(re.search(r"\b(?:no soy (?:el |la )?(?:duen[oa]|propietari[oa])|(?:el|la) (?:duen[oa]|propietari[oa]) es (?:otra persona|otr[oa]|(?:el |la )?(?:sr[a]?\.?|senor[a]?|don|dona)\s+\w+))\b",s))

def _stale_listing(s):
    return bool(re.search(r"\b(?:aviso|anuncio|publicacion) (?:es |esta )?(?:muy )?(?:antigu[oa]|viejo|desactualizad[oa])\b",s))


def _stale_contact(s):
    return bool(re.search(r"\b(?:aviso|anuncio|publicacion) (?:es |esta )?(?:muy )?(?:antigu[oa]|viejo|desactualizad[oa])\b",s)
                and re.search(r"\b(?:no tengo nada (?:ahi|alli|en esa propiedad)|no tengo relacion con (?:esa|la) propiedad)\b",s))

def _disposition_flags(s):
    """Specific stated outcomes; never infer availability from ambiguous phrasing."""
    change_rent=bool(re.search(r'\b(?:ahora (?:la |lo )?(?:arriendo|voy a arrendar|ofrezco en arriendo)|(?:decidi|decidimos|preferi|preferimos) (?:mejor )?arrendar(?:la|lo)?|(?:la|lo) puse en arriendo|(?:cambie|cambiamos) (?:la |lo )?(?:a arriendo|de venta a arriendo)|ya no (?:la |lo )?(?:vendo|vendemos).{0,60}\b(?:arriendo|arrendar))\b',s))
    change_sale=bool(re.search(r'\b(?:ahora (?:la |lo )?(?:vendo|voy a vender)|(?:decidi|decidimos) vender(?:la|lo)?|(?:cambie|cambiamos) (?:la |lo )?(?:a venta|de arriendo a venta)|ya no (?:la |lo )?arriendo.{0,60}\b(?:vendo|vender))\b',s))
    sold=bool(re.search(r'\b(?:ya (?:lo |la )?vendi|(?<!no )lo vendi|(?<!no )la vendi|ya se vendio|(?<!no )\bse vendio|(?:ya )?(?:esta|fue) vendid[oa]|(?:propiedad|casa|departamento) vendid[oa])\b|^vendid[oa](?:[,.! ]|$)',s))
    rented=bool(re.search(r'\b(?:ya (?:lo |la )?arrende|(?<!no )lo arrende|(?<!no )la arrende|ya se arrendo|(?<!no )\bse arrendo|(?:ya )?(?:esta|fue) arrendad[oa]|(?:propiedad|casa|departamento) arrendad[oa])\b|^arrendad[oa](?:[,.! ]|$)',s))
    withdrawn=bool(re.search(r'\b(?:ya no (?:la |lo )?(?:vendo|vendemos|vende|vendera|quiere vender|quieren vender|esta en venta|sigue en venta|arriendo|arrendamos)|(?:me|nos|se) arrepenti(?:mos|eron)? de (?:vender|arrendar)|(?:me|nos|se) arrepintie(?:ron|mos) de (?:vender|arrendar)|(?:decidi|decidimos|decidieron) no (?:vender|arrendar)|(?:ya )?(?<!no )(?:desisti|desistimos|desistio|desistieron) de (?:vender|arrendar)|retire el aviso|retiramos (?:el aviso|la publicacion)|sacamos (?:el aviso|la publicacion|de venta))\b',s))
    vacation=bool(re.search(r'\b(?:vacaciones|de viaje|fuera del pais|fuera de santiago)\b',s))
    future=bool(re.search(r'\b(?:mas rato|mas adelante|otro dia|otra semana|en (?:una|dos|tres|unas) semanas?|en (?:unos|algunos|un par de) dias|la proxima semana|la otra semana|a la vuelta|de vuelta de vacaciones|cuando (?:vuelva|regrese)|pasando las fiestas|despues de las fiestas|al regreso|en enero|en febrero|en marzo|en abril|en mayo|en junio|en julio|en agosto|en septiembre|en octubre|en noviembre|en diciembre)\b',s))
    request=bool(re.search(r'\b(?:llamame|llamenme|llameme|escribeme|escribanme|escribame|contactame|contactenme|contacteme|llam(?:a|en|e)me|me (?:puedes|pueden|puede) (?:llamar|escribir|contactar)|volvamos a (?:hablar|conversar)|hablamos|conversamos|retomemos|comunicate|comuniquense)\b',s))
    specific_time=bool(re.search(r'\b(?:manana|hoy|lunes|martes|miercoles|jueves|viernes|sabado|domingo|despues|luego|tarde|noche|a las|\d{1,2}[:.]\d{2}|(?:el )?\d{1,2} de (?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre))\b',s))
    later=bool(vacation or (request and (future or specific_time)) or future)
    # A different listing is not a confirmed replacement for this property.
    another=bool(re.search(r'\b(?:tengo otr[oa]|otra propiedad|otro departamento|otra casa|otro inmueble)\b',s))
    still_sale=bool(rented and re.search(r'\b(?:pero|igual|aunque)\b.{0,80}\b(?:esta en venta|sigue en venta|lo vendo|la vendo|vendo|venta|vender)\b',s) and not change_rent)
    return {'change_rent':change_rent,'change_sale':change_sale,'sold':sold,'rented':rented,'withdrawn':withdrawn,
        'vacation':vacation,'future':future,'request':request,'later':later,'another':another,'still_sale':still_sale}


def _classify_base(text):
    """Classify explicit meaning, never assume that available means consent."""
    s = normalize(text)
    if not s:
        return "REVIEW"
    if _neutral_ack(s):
        return "NO_SIGNAL"
    flags = _disposition_flags(s)
    # A negative contact request bounded by a time is not a permanent STOP.
    # Critical because explicit STOP now creates a durable phone suppression.
    stop_phrase=r'no (?:quiero que |deseo que )?(?:me )?(?:contacten|contactes|escriban|escribas|llamen|llames|envien|manden)|no (?:quiero|deseo) recibir mensajes'
    time_phrase=r'hasta|por ahora|por el momento|esta semana|hoy|mientras'
    temporary_stop=bool((re.search(r'(?:'+stop_phrase+r')\b[^,.!?;]{0,38}\b(?:'+time_phrase+r')\b',s)
        or re.search(r'\b(?:por ahora|por el momento|esta semana|hoy)\b[, ]{1,5}(?:'+stop_phrase+r')\b',s))
        and not re.search(r'\b(?:nunca mas|elimin(?:en|a) mi numero|darme de baja)\b',s))
    if temporary_stop:
        return "CONTACT_LATER"
    # Opt-out overrides every other signal; not interested is not automatically
    # an opt-out from future communications unless they actually say so.
    if re.search(r"\b(?:no (?:me )?(?:contacten|contactes|escriban|escribas|llamen|llames)|no (?:quiero|deseo) (?:recibir|mas mensajes|que me (?:escriban|contacten|llamen))|(?:dejen|deja) de (?:escribirme|contactarme|llamarme)|darme de baja|elimin(?:a|ar|an|e|en) mi numero|borr(?:a|en) mi numero|no me molesten|no me envien mas mensajes|no me manden mas mensajes|saquenme de (?:la |su )?lista|no insist(?:an|as)|no me vuelv(?:an|as) a (?:contactar|escribir|llamar))\b|^(?:stop|baja|salir)[.! ]*$", s):
        return "OPT_OUT"
    wrong_contact = bool(re.search(r"\b(?:numero equivocado|se equivocaron de numero|no conozco (?:esa|la) propiedad|no tengo (?:esa|ninguna) propiedad)\b", s))
    # Negation around professional status must not turn into a broker match.
    broker_neg = bool(re.search(r"\b(?:no soy|no somos|no trabajo como|no trabajamos como)\s+(?:un[a]?\s+)?(?:corredor[a]?|broker|agente inmobiliari[oa])\b", s))
    broker_pos = bool(re.search(r"\b(?:soy|somos|trabajo como|trabajamos como)\s+(?:un[a]?\s+)?(?:corredor[a]?|broker|agente inmobiliari[oa])\b|\b(?:soy|somos) (?:de una |de la )?(?:inmobiliaria|oficina de corretaje)\b", s))
    if broker_pos and not broker_neg:
        return "BROKER"
    if wrong_contact or _stale_contact(s):
        return "WRONG_CONTACT"
    # An owner with another agent is not necessarily a broker.
    represented = bool(re.search(r"\b(?:ya )?(?:tengo|tenemos|estoy con|estamos con|trabajo con|trabajamos con)\s+(?:un[a]?\s+|mi\s+|nuestro[a]?\s+)?(?:corredor[a]?|inmobiliaria|agencia)\b|\b(?:tengo|tenemos|firme|firmamos) (?:una? )?(?:exclusividad|contrato de exclusividad)\b", s))
    if re.search(r"\bno\s+(?:tengo|tenemos|estoy con|estamos con|trabajo con|trabajamos con)\s+(?:un[a]?\s+|mi\s+)?(?:corredor[a]?|inmobiliaria|agencia)\b",s):
        represented=False
    unavailable = bool(re.search(r"\b(?:ya (?:se|esta|fue) (?:vendid[oa]|arrendad[oa]|vendio|arrendo)|ya (?:vendi|arrende)|no (?:esta|sigue) disponible|retire el aviso|ya no (?:esta|la vendo|lo vendo|la arriendo|lo arriendo)|(?:propiedad|casa|departamento) (?:vendid[oa]|arrendad[oa]))\b|^(?:vendid[oa]|arrendad[oa])(?:[,.! ]|$)", s))
    negative = bool(re.search(r"\b(?:no me interesa|no estoy interesad[oa]|no nos interesa|no estamos interesad[oa]s|ya no me interesa|no tengo interes|no tengo mas interes|no necesitamos|no necesito|no trabajo con corredores|no trabajamos con corredores|corredores abstenerse|solo trato directo|sin corredores|prefiero vender(?:lo|la)? directamente|no acepto corretaje|no (?:quiero|queremos) (?:trabajar|vender|arrendar) con ustedes)\b|^no[, ]+gracias[.! ]*$", s))
    later = flags["later"] or bool(re.search(r"\b(?:por ahora no|no me interesa por ahora|no me interesa por el momento|mas adelante|en otro momento|contact(?:ame|enme|enos) (?:luego|despues|mas adelante)|escrib(?:eme|anme) (?:luego|despues|mas adelante)|por el momento no)\b",s))
    # Avoid positive pattern embedded in a negated sentence.
    positive = bool(re.search(r"\b(?:me interesa (?:su|el|los|que|conversar|hablar|reunirme)|(?:si,? )?estoy interesad[oa]|podemos (?:conversar|reunirnos)|coordinemos|agendemos|cuando podemos (?:hablar|reunirnos)|si,? (?:me interesa|conversemos)|conversemos|hablemos|llamame para conversar)\b|^me interesa[.! ]*$", s))
    positive = positive or bool(re.search(r"\b(?:pero|aunque|sin embargo)[, ]+me interesa\b",s))
    positive = positive or bool(re.search(r'\bme interesa[,.;! ]+(?:llamame|contactame|escribeme|hablemos|conversemos)\b',s))
    info = bool(re.search(r"\b(?:cuanto cobran|cual es (?:la|su) comision|como trabajan|que servicios ofrecen|mas informacion|me pueden explicar|mandame informacion|enviame informacion|envien informacion|trabajan con exclusividad|requieren exclusividad|cual es (?:el|su) costo|que cobran|como funciona)\b", s))
    owner = bool(re.search(r"\b(?:soy (?:(?:el|la) )?(?:duen[oa]|propietari[oa])|es mia|es mio|venta directa|si,? (?:esta|sigue) disponible|(?:esta|sigue) disponible|todavia (?:esta|la tengo|lo tengo))\b", s))
    if re.search(r"\bno soy (?:(?:el|la) )?(?:duen[oa]|propietari[oa])\b",s):
        owner=False
    if flags["change_rent"] or flags["change_sale"] or flags["withdrawn"] or flags["sold"] or flags["rented"]:
        if flags["another"] or (flags["sold"] and flags["rented"]):
            return "REVIEW"
        if flags["still_sale"]:
            return "OWNER_AVAILABLE"
        unavailable = True
    # Self-sale for now is not a callback request or permission to send again.
    if _self_selling(s) and not (unavailable or represented):
        return "REVIEW" if positive or info else "NOT_INTERESTED"
    if _non_owner(s) and not unavailable:
        return "REVIEW"
    # Explicitly qualified replies should stay in human review if their
    # clauses conflict. In particular, don't auto-promote a negated offer.
    if negative:
        if re.search(r"\b(?:pero|aunque|sin embargo)\b",s) and (positive or info):
            return "REVIEW"
        return "CONTACT_LATER" if later else "NOT_INTERESTED"
    if unavailable:
        return "REVIEW" if positive and re.search(r"\b(?:pero|aunque|sin embargo)\b",s) else "UNAVAILABLE"
    if represented:
        return "REVIEW" if positive or info else "REPRESENTED"
    if later:
        return "OPPORTUNITY" if positive and flags["request"] else "CONTACT_LATER"
    if positive:
        return "OPPORTUNITY"
    if info:
        return "INFO"
    if owner:
        return "OWNER_AVAILABLE"
    return "REVIEW"


# The commercial strength of a reply is distinct from availability and role.
_INTEREST_STATES=("INITIAL_INTEREST","OPPORTUNITY")
_BLOCKED_STATES=("OPT_OUT","BROKER","WRONG_CONTACT","UNAVAILABLE","NOT_INTERESTED","REPRESENTED")
_DATE_PATTERN=r"\b(?:el )?\d{1,2} de (?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre)\b"

def _commercial_signals(s):
    proposal=bool(re.search(r"\b(?:envi(?:a|e|en)(?:me|nos)|mand(?:a|e|en)(?:me|nos)|pasame|preparen|me (?:pueden|podrian) (?:mandar|enviar|hacer|preparar)|pueden (?:mandar|enviar|hacer|preparar)(?:me|nos)?)\s+(?:una |su |la )?propuesta\b",s))
    engagement=bool(re.search(r"\b(?:quiero|queremos|me gustaria|nos gustaria|me interesa|nos interesa|estoy interesad[oa]|estamos interesados) (?:que (?:ustedes|procasa) (?:me |nos )?(?:vendan|arrienden|ayuden|gestionen|comercialicen)|(?:vender|arrendar|trabajar|contratar|hacerlo) con ustedes|contratar(?:los|las| sus servicios)|trabajar con procasa)\b|\b(?:quiero|queremos) que (?:me |nos )?(?:ayuden a vender|ayuden a arrendar)\b",s))
    pricing=bool(re.search(r"\b(?:valorizacion|tasacion|cuanto vale|cuanto cuesta (?:el |la )?(?:informe|tasacion)|precio de mercado|valor de mi (?:casa|departamento|propiedad))\b",s))
    objection=bool(re.search(r"\b(?:no (?:quiero|deseo|acepto) (?:firmar )?(?:una )?exclusividad|sin exclusividad|comision (?:muy )?(?:alta|cara)|no quiero pagar comision)\b",s))
    conditional=bool(re.search(r"\b(?:si (?:tienen|consiguen|encuentran) (?:un )?(?:comprador|arrendatario|cliente)|si (?:no cobran|no exigen exclusividad)|si se dan las condiciones)\b",s))
    generic=bool(re.search(r"\b(?:me interesa|nos interesa|me gustaria (?:conocer|saber|conversar)|quiero (?:conocer|saber) (?:mas|como)|interesad[oa] en conocer|conversemos|hablemos)\b",s))
    # No automatic commercial upgrade in negated or hypothetical contracting clauses.
    conflict=bool(re.search(r"\b(?:no (?:quiero|queremos|me interesa|nos interesa|deseo|deseamos|estoy interesad[oa])|nunca|solo quiero saber|solamente quiero saber)\b",s))
    return dict(proposal=proposal,engagement=engagement,pricing=pricing,objection=objection,
                conditional=conditional,generic=generic,conflict=conflict)


def _context_answer(s, outbound):
    """Short answers only when a distinct, earlier verified question is available."""
    if not outbound:return None
    yes=bool(re.fullmatch(r"(?:si(?: claro| gracias| por favor)?|dale|de acuerdo|perfecto|claro que si|por supuesto)[,.! ]*",s))
    no=bool(re.fullmatch(r"(?:no|no gracias)[,.! ]*",s))
    if not (yes or no):return None
    raw=normalize(outbound)
    # Never interpret an answer to an ambiguous multi-question message.
    if raw.count("?")!=1:return None
    q=raw.rsplit("¿",1)[-1].split("?",1)[0]
    if re.search(r"\b(?:sigue|esta|continua|todavia tienes)\b.{0,45}\bdisponible\b",q):
        return "AVAILABLE" if yes else "UNAVAILABLE"
    if re.search(r"\b(?:te gustaria|te interesa|quieres|deseas|le gustaria|le interesa)\b.{0,65}\b(?:conocer|saber|conversar|contar|hablar|explicar|apoyo|ayuda)\b",q):
        return "INITIAL_INTEREST" if yes else "NOT_INTERESTED"
    if re.search(r"\b(?:te (?:envio|enviamos|mando|mandamos)|quieres que te (?:envie|enviemos)|te gustaria recibir)\b.{0,60}\bpropuesta\b.{0,50}\b(?:vender|arrendar|corretaje|comercializar)\b",q):
        return "OPPORTUNITY" if yes else "NOT_INTERESTED"
    return None


def classify_reply(text, *, previous_outbound=None):
    s=normalize(text)
    base=_classify_base(text)
    # No positive inference may override these explicit dispositions.
    if base in _BLOCKED_STATES:
        return base
    signals=_commercial_signals(s)
    flags=_disposition_flags(s)
    if _stale_listing(s):
        return "REVIEW"
    if _non_owner(s) or flags["another"]:
        return base
    if base=="REVIEW" and re.search(r"\b(?:no (?:trabajo|trabajamos) con corredores|corredores abstenerse|solo trato directo|no acepto corretaje|(?<!no )(?:ya )?(?:tengo|tenemos|estoy con|estamos con) (?:un[a]? )?(?:corredor[a]?|inmobiliaria))\b",s):
        return base
    if flags["sold"] or flags["rented"] or flags["withdrawn"] or flags["change_rent"] or flags["change_sale"]:
        return base
    # Preserve explicitly time-bounded refusal; it is not consent.
    if base=="CONTACT_LATER" and re.search(r"\bno (?:me|quiero|deseo)\b",s):
        return base
    if signals["objection"] and base in ("REVIEW","OPPORTUNITY","INFO","OWNER_AVAILABLE"):
        return "INFO"
    if signals["pricing"] and not (signals["engagement"] or signals["proposal"]) and (base in ("REVIEW","INFO","OWNER_AVAILABLE") or re.search(r"\b(?:solo|solamente) quiero saber\b",s)):
        return "INFO"
    if signals["conflict"] and base in ("REVIEW","OPPORTUNITY"):
        return "REVIEW"
    if not signals["conflict"]:
        if signals["conditional"]:
            return "INITIAL_INTEREST"
        if signals["engagement"] or signals["proposal"]:
            return "OPPORTUNITY"
        if signals["objection"] or (signals["pricing"] and not signals["generic"]):
            return "INFO"
        if base=="OPPORTUNITY" or signals["generic"]:
            return "INITIAL_INTEREST"
    if base in ("NO_SIGNAL","REVIEW"):
        contextual=_context_answer(s,previous_outbound)
        if contextual:
            return "OWNER_AVAILABLE" if contextual=="AVAILABLE" else contextual
    return base


def reply_details(text, *, operation=None, previous_outbound=None):
    """Granular Stage-1 interpretation. Labels only: never schedule or send."""
    s=normalize(text);category=classify_reply(text,previous_outbound=previous_outbound);flags=_disposition_flags(s)
    signals=_commercial_signals(s);context=_context_answer(s,previous_outbound)
    detail=category;label=LABELS.get(category,"Revisar respuesta")
    if category=="NO_SIGNAL":
        detail,label="ACKNOWLEDGEMENT","Cortesía / acuse de recibo"
    elif category=="WRONG_CONTACT" and _stale_contact(s):
        detail,label="STALE_LISTING_CONTACT","Aviso antiguo · contacto sin vínculo aparente"
    elif category=="NOT_INTERESTED" and _self_selling(s):
        detail,label="SELF_SELLING_NOW","Venta directa por ahora · sin interés confirmado"
    elif category=="REVIEW" and _stale_listing(s):
        detail,label="STALE_LISTING","Aviso antiguo · confirmar información"
    elif category=="REVIEW" and re.search(r"\b(?:no soy|no somos)\s+(?:un[a]?\s+)?(?:corredor[a]?|broker)\b",s):
        detail,label="BROKER_DENIED","Niega ser corredor · verificar"
    elif category=="REVIEW" and _non_owner(s):
        detail,label="THIRD_PARTY_CONTACT","Contacto no propietario · verificar"
    elif category=="BROKER" and re.search(r'\bcanje\b',s):
        detail,label="BROKER_CANJE","Corredor · propone canje"
    elif category=="REPRESENTED":
        if re.search(r"\b(?:pero|aunque)\b.{0,35}\b(?:no estoy conforme|no estamos conformes|no estoy satisfech[oa]|no me ha funcionado)\b",s):
            detail,label="REPRESENTED_POSSIBLE_OPENNESS","Tiene corredor · posible apertura, revisar"
        else:detail,label="REPRESENTED","Ya trabaja con un corredor"
    elif category=="UNAVAILABLE":
        if flags["change_rent"]:detail,label="CHANGED_TO_RENT","Retirada de venta · ahora en arriendo"
        elif flags["change_sale"]:detail,label="CHANGED_TO_SALE","Retirada de arriendo · ahora en venta"
        elif flags["withdrawn"]:detail,label="WITHDRAWN","Retirada de comercialización"
        elif flags["sold"]:detail,label="SOLD","Propiedad vendida"
        elif flags["rented"]:detail,label="RENTED","Propiedad arrendada"
    elif category=="OWNER_AVAILABLE" and flags["still_sale"]:
        detail,label="RENTED_STILL_FOR_SALE","Arrendada · continúa en venta"
    elif category=="OWNER_AVAILABLE":
        owner=bool(re.search(r"(?<!no )\bsoy (?:el |la )?(?:duen[oa]|propietari[oa])\b",s))
        available=bool(re.search(r"\b(?:sigue|esta|todavia esta) disponible\b",s)) and not re.search(r"\bno (?:sigue|esta) disponible\b",s)
        if (available or context=="AVAILABLE") and not owner:detail,label="AVAILABILITY_ONLY","Disponible · identidad sin confirmar"
        elif owner and not available:detail,label="OWNER_CONFIRMED","Propietario declarado · disponibilidad sin confirmar"
    elif category=="INFO":
        if signals["objection"]:detail,label="COMMERCIAL_OBJECTION","Objeción comercial"
        elif signals["pricing"]:detail,label="VALUATION_QUERY","Consulta de valorización"
    elif category=="OPPORTUNITY":
        if flags["request"]:detail,label="QUALIFIED_CALLBACK","Oportunidad calificada · solicita contacto"
        elif signals["proposal"] or context=="OPPORTUNITY":detail,label="PROPOSAL_REQUESTED","Oportunidad calificada · solicita propuesta"
        else:detail,label="QUALIFIED_INTEREST","Oportunidad calificada · interés en contratar"
    elif category=="INITIAL_INTEREST":
        if signals["conditional"]:detail,label="CONDITIONAL_INTEREST","Interés condicionado · verificar"
        elif flags["request"] and flags["later"]:detail,label="INTEREST_FOLLOWUP","Interés inicial · solicita contacto posterior"
    elif category=="CONTACT_LATER":
        if re.search(_DATE_PATTERN,s) and flags["request"]:
            detail,label="CALLBACK_DATE","Solicita contacto en fecha indicada"
        elif flags["vacation"]:
            detail,label="VACATION","Contacto aplazado · vacaciones/viaje"
        elif re.search(r'\b(?:proxima semana|otra semana)\b',s):
            detail,label="NEXT_WEEK","Contacto solicitado · otra semana"
        elif re.search(r'\b(?:mas rato|hoy mas tarde|esta tarde)\b',s):
            detail,label="LATER_TODAY","Contacto solicitado · más tarde"
        elif category=="CONTACT_LATER" and flags["request"]:
            detail,label="CALLBACK_REQUESTED","Solicita contacto posterior"
    elif category=="REVIEW" and flags["another"]:
        detail,label="NEW_PROPERTY_REVIEW","Otra propiedad mencionada · revisar"
    level=5 if detail=="QUALIFIED_CALLBACK" else 4 if category=="OPPORTUNITY" else 3 if category=="INITIAL_INTEREST" else 2 if category=="INFO" else 1 if detail in ("AVAILABILITY_ONLY","RENTED_STILL_FOR_SALE") else 0
    return {"category":category,"detail":detail,"label":label,"commercial_level":level,
            "opportunity_qualified":bool(level>=4),
            "followup_requested":bool(flags["request"] and flags["later"] and category in ("CONTACT_LATER","OPPORTUNITY","INITIAL_INTEREST")),
            "requires_review":(category=="REVIEW" and detail!="ACKNOWLEDGEMENT") or detail in ("NEW_PROPERTY_REVIEW","STALE_LISTING_CONTACT","REPRESENTED_POSSIBLE_OPENNESS")}


def conversation_details(messages, *, opt_out=False, operation=None, outbound=()):
    """Main conversation intent and newest-message intent, based on canonical
    inbound turns (newest first). A neutral turn never erases evidence.
    This projection cannot change a commercial ficha, create a management
    credit, authorize contact, or initiate a follow-up.
    """
    messages=list(messages)
    entries=[]
    for j,m in enumerate(messages):
        text=m.get("content") if isinstance(m,dict) else m
        prior_outbound=None
        if isinstance(m,dict) and m.get("timestamp") and re.fullmatch(r"(?:si(?: claro| gracias| por favor)?|dale|de acuerdo|perfecto|claro que si|por supuesto|no|no gracias)[,.! ]*",normalize(text)):
            stamp=m["timestamp"]
            previous=messages[j+1] if j+1<len(messages) else None
            previous_stamp=previous.get("timestamp") if isinstance(previous,dict) else None
            earlier=[o for o in outbound if isinstance(o,dict) and o.get("timestamp")
                     and o["timestamp"].replace(microsecond=0)<stamp.replace(microsecond=0)
                     and (previous_stamp is None or o["timestamp"]>previous_stamp)]
            if earlier:
                newest=max(o["timestamp"] for o in earlier)
                # Any conflicting or equal-second ambiguity stays human review.
                texts={str(o.get("content") or "") for o in earlier if o["timestamp"]==newest}
                if len(texts)==1:prior_outbound=texts.pop()
        detail=reply_details(text,operation=operation,previous_outbound=prior_outbound)
        ident=str(m.get("_id") or m.get("id") or "") if isinstance(m,dict) else ""
        entries.append((detail,ident))
    latest,latest_id=entries[0] if entries else (
        {"category":"NO_SIGNAL","detail":"NO_SIGNAL","label":"Sin respuesta registrada",
         "requires_review":False,"followup_requested":False},"")
    primary,primary_id=latest,latest_id
    review=latest["requires_review"]
    retained=False
    # STOP is durable, including an older delivery received out of order.
    stop=next(((d,i) for d,i in entries if d["category"]=="OPT_OUT"),None)
    wrong=next(((d,i) for d,i in entries if d["category"]=="WRONG_CONTACT"),None)
    if opt_out or stop:
        primary,primary_id=stop or ({"category":"OPT_OUT","detail":"OPT_OUT","label":LABELS["OPT_OUT"],
                                      "requires_review":False,"followup_requested":False},"")
        retained=primary_id!=latest_id or latest["category"]!="OPT_OUT"
        review=False
    elif wrong:
        primary,primary_id=wrong
        retained=primary_id!=latest_id
        review=primary["requires_review"] or (retained and latest["detail"]!="ACKNOWLEDGEMENT")
    elif latest["detail"]=="ACKNOWLEDGEMENT":
        # Re-evaluate from the nearest non-neutral turn, preserving prior review
        # requirements exactly as if the final courtesy had not arrived.
        prior_index=next((j for j,(d,i) in enumerate(entries[1:],1) if d["detail"]!="ACKNOWLEDGEMENT"),None)
        if prior_index is not None:
            prior=conversation_details(messages[prior_index:],operation=operation,outbound=outbound)
            primary={"category":prior["primary_intent"],"detail":prior["primary_detail"],
                     "label":prior["primary_label"],"requires_review":prior["requires_review"],
                     "followup_requested":prior["followup_requested"],"commercial_level":prior["commercial_level"]}
            primary_id=prior["primary_message_id"] or "";retained=True;review=prior["requires_review"]
        else:
            primary={"category":"NO_SIGNAL","detail":"NO_SIGNAL","label":"Sin respuesta comercial concluyente",
                     "requires_review":False,"followup_requested":False}
            primary_id="";review=False
    elif latest["category"]=="REVIEW" and len(entries)>1 and re.fullmatch(
            r"(?:manana|hoy|el (?:lunes|martes|miercoles|jueves|viernes|sabado|domingo)|(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo))(?:\s+(?:a las? [\w: ]{1,30}|en la (?:manana|tarde)|por la (?:manana|tarde)))?[.! ]*",
            normalize(messages[0].get("content") if isinstance(messages[0],dict) else messages[0])):
        # A date/hour alone may express a preference, never a new permission.
        prior=conversation_details(messages[1:],operation=operation,outbound=outbound)
        if prior["primary_intent"] in _INTEREST_STATES and not prior["requires_review"]:
            primary={"category":prior["primary_intent"],"detail":"INTEREST_SCHEDULE_PREFERENCE",
                     "label":prior["primary_label"]+" · indica horario",
                     "requires_review":False,"followup_requested":prior["followup_requested"],
                     "commercial_level":prior["commercial_level"]}
            primary_id=prior["primary_message_id"] or "";retained=True;review=False
    elif latest["category"]=="REVIEW":
        # Ambiguous newer wording warrants review but must not erase a confirmed
        # terminal state. A clear changed disposition is handled independently.
        terminal=next(((d,i) for d,i in entries[1:] if d["category"] in ("UNAVAILABLE","NOT_INTERESTED","BROKER","REPRESENTED","OWNER_AVAILABLE","OPPORTUNITY","INITIAL_INTEREST")),None)
        if terminal and terminal[0]["category"] in ("UNAVAILABLE","NOT_INTERESTED","BROKER","REPRESENTED") and not (latest["detail"]=="BROKER_DENIED" and terminal[0]["category"]=="BROKER"):
            primary,primary_id=terminal;retained=True;review=True
    elif latest["category"] in ("INFO","OPPORTUNITY","INITIAL_INTEREST","CONTACT_LATER"):
        # An availability fact cannot be undone by a question, vague interest
        # or a callback. Only a new explicit availability/disposition can do so.
        terminal=next(((d,i) for d,i in entries[1:] if d["category"] in ("UNAVAILABLE","OWNER_AVAILABLE")),None)
        if terminal and terminal[0]["category"]=="UNAVAILABLE":
            primary,primary_id=terminal;retained=True;review=True
        elif latest["category"] in ("INFO","INITIAL_INTEREST") or (latest["category"]=="CONTACT_LATER" and latest["followup_requested"]):
            # Like an active lead request, a confirmed opportunity survives
            # a routine question or an explicitly requested scheduling turn.
            prior=next(((d,i) for d,i in entries[1:] if d["category"] in ("OPPORTUNITY","INITIAL_INTEREST","NOT_INTERESTED","BROKER","REPRESENTED","CONTACT_LATER")),None)
            if prior and prior[0]["category"] in _INTEREST_STATES and (latest["category"]!="INITIAL_INTEREST" or prior[0]["category"]=="OPPORTUNITY"):
                primary,primary_id=prior;retained=True;review=False
                if latest["followup_requested"]:
                    primary=dict(primary,followup_requested=True,detail="QUALIFIED_CALLBACK" if primary["category"]=="OPPORTUNITY" else "INTEREST_FOLLOWUP",label="Oportunidad calificada · solicita contacto" if primary["category"]=="OPPORTUNITY" else "Interés inicial · solicita contacto posterior",commercial_level=5 if primary["category"]=="OPPORTUNITY" else 3)
            elif prior and latest["category"]=="INFO":
                primary,primary_id=prior;retained=True;review=True
    # Disentangle what is asserted about the property / contact from commercial
    # readiness. Historical role contradictions prevent qualifying an opportunity.
    role="UNKNOWN";availability="UNKNOWN"
    for j,(d,i) in enumerate(entries):
        raw=normalize(messages[j].get("content") if isinstance(messages[j],dict) else messages[j])
        if role=="UNKNOWN":
            if d["category"]=="BROKER":role="BROKER"
            elif d["category"]=="WRONG_CONTACT" or _non_owner(raw):role="THIRD_PARTY"
            elif re.search(r"(?<!no )\bsoy (?:el |la )?(?:duen[oa]|propietari[oa])\b",raw):role="OWNER_DECLARED"
            elif d["category"]=="REPRESENTED":role="REPRESENTED"
        if availability=="UNKNOWN":
            if d["detail"] in ("SOLD","RENTED","WITHDRAWN","CHANGED_TO_RENT","CHANGED_TO_SALE","UNAVAILABLE"):
                availability=d["detail"]
            elif d["detail"]=="NEW_PROPERTY_REVIEW":
                f=_disposition_flags(raw)
                if f["sold"]:availability="SOLD"
                elif f["rented"]:availability="RENTED"
            elif d["detail"] in ("AVAILABILITY_ONLY","RENTED_STILL_FOR_SALE") or (d["category"]=="OWNER_AVAILABLE" and re.search(r"\b(?:sigue|esta) disponible\b",raw)):
                availability="AVAILABLE"
    level=primary.get("commercial_level",0)
    qualified=bool(level>=4 and primary["category"]=="OPPORTUNITY" and not review
                   and role not in ("BROKER","THIRD_PARTY","REPRESENTED")
                   and availability in ("UNKNOWN","AVAILABLE"))
    if primary["category"]=="OPPORTUNITY" and not qualified:
        review=True
        primary=dict(primary,category="REVIEW",detail="OPPORTUNITY_NEEDS_REVIEW",
                     label="Señal comercial · revisar identidad o disponibilidad")
        level=min(level,3)
    return {"version":3,"commercial_level":level,"opportunity_qualified":qualified,
            "stated_role":role,"availability":availability,"primary_intent":primary["category"],"primary_detail":primary["detail"],
            "primary_label":primary["label"],"primary_message_id":primary_id or None,
            "last_turn_intent":"NO_SIGNAL" if latest["detail"]=="ACKNOWLEDGEMENT" else latest["category"],
            "last_turn_detail":latest["detail"],"last_turn_label":latest["label"],
            "last_turn_commercial_level":latest.get("commercial_level",0),
            "last_turn_requires_review":latest["requires_review"],
            "last_message_id":latest_id or None,"message_count":len(entries),
            "retained_prior":retained,"requires_review":bool(review),
            "followup_requested":bool(primary.get("followup_requested") and not review and primary["category"]!="OPT_OUT")}


def classify_thread(messages, *, opt_out=False):
    summary=conversation_details(messages,opt_out=opt_out)
    # Preserve the legacy admin-test sentinel for neutral-only conversations.
    intent=summary["primary_intent"]
    return ("REVIEW" if intent=="NO_SIGNAL" else intent),summary["retained_prior"]
