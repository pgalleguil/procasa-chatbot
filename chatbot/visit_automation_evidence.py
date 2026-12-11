"""Conservative text evidence extraction for visit automation.

Pure functions, no external calls. Source authentication, property correlation
and message chronology are mandatory inputs from the eventual dispatcher.
Unknown/ambiguous language never authorizes a document or an outbound message.
"""
from __future__ import annotations

from datetime import timedelta
import re
import unicodedata

from .visit_automation_policy import valid_client_field, utc


def plain(text):
    return "".join(c for c in unicodedata.normalize("NFKD", str(text or "").casefold())
                   if not unicodedata.combining(c)).strip()


def normalized(text):
    return re.sub(r"\s+", " ", re.sub(r"[¡!¿?,.;:]+", " ", plain(text))).strip()


def owner_reply(text, *, correlated=False, unique_open_request=False, operation=None, single_question=False):
    """Only exact, explicit owner evidence; no generic LLM approval."""
    if not correlated or not unique_open_request:
        return "review"
    t = normalized(text)
    if not t or "?" in str(text) or re.search(r"\b(?:otra|otro|creo|quizas|tal vez|parece|depende|no se|no estoy segur[oa]|si se|si queda)\b", t):
        return "review"
    if re.search(r"\b(?:pero|aunque|salvo|excepto|siempre que)\b", t):
        return "review"
    if re.search(r"\b(?:no (?:la |lo )?(?:vendi|vendimos|arrende|arrendamos)|no esta (?:vendid[oa]|arrendad[oa]|reservad[oa]))\b", t):
        return "review"
    if re.search(r"\bpara (?:la |el )?(?:venta|arriendo)\b", t):
        stated = "Arriendo" if re.search(r"\bpara (?:el )?arriendo\b", t) else "Venta"
        if operation != stated:
            return "review"
    if re.fullmatch(r"(?:hola |buenas |buenos dias )?(?:no |no gracias |ya )?(?:la |lo |el departamento |la casa |la propiedad )?(?:vendi|vendimos|arrende|arrendamos|esta vendid[oa]|esta arrendad[oa]|se vendio|se arrendo|no esta disponible|ya no esta disponible|no sigue disponible)(?: gracias| saludos)?", t):
        return "unavailable"
    if re.fullmatch(r"(?:ya )?(?:esta reservad[oa]|la tengo reservada|lo tengo reservado|esta en reserva)(?: gracias)?", t):
        return "reserved_property"
    if re.fullmatch(r"(?:por ahora )?(?:no recibo visitas|no recibimos visitas|no quiero visitas|no autorizo visitas|no podemos recibir visitas)(?: por ahora| gracias)?", t):
        return "suspended"
    if re.search(r"\b(?:cambio el precio|cambie el precio|subio el precio|bajo el precio|nuevo precio)\b", t):
        return "price_changed"
    if re.fullmatch(r"(?:hola |buenas |buenos dias )?(?:si )?(?:(?:la propiedad |la casa |el departamento )?(?:sigue disponible|esta disponible|continua disponible)|disponible)(?: para (?:venta|la venta|arriendo|el arriendo))?(?: gracias| saludos)?", t):
        # Do not treat the conditional form as affirmative without punctuation.
        if t.startswith("si ") and not re.match(r"^\s*sí\b|^\s*si\s*[,!.]", str(text), re.I):
            return "review"
        return "available"
    # A short yes/no is valid ONLY when the stored, correlated outbound was
    # the new single availability question, not an older compound message.
    if single_question:
        if t in {"si", "si gracias", "si claro", "claro que si", "si por supuesto"}:
            return "available"
        if t in {"no", "no gracias"}:
            return "unavailable"
        if re.fullmatch(r"(?:si )?(?:pueden mostrar(?:la|lo)|pueden visitar(?:la|lo)|pueden hacer visitas)(?: gracias)?", t):
            return "available"
    return "review"


EMAIL = re.compile(r"(?<![\w@.+-])[A-Za-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}(?![\w@.-])")
RUT = re.compile(r"(?<![\w\d])(?:\d{1,2}\.\d{3}\.\d{3}|\d{7,8})\s*-\s*[\dKk](?![\w\d])")
NAME = re.compile(r"(?:^|[;\n])\s*(?:mi nombre(?: completo)? es|me llamo|nombre(?: completo)?\s*:)\s*([^\n;,]+)", re.I)
DAYS = r"lunes|martes|miercoles|jueves|viernes|sabado|domingo"
DAY_ALIASES = {"miercoles": "miércoles", "sabado": "sábado"}


def client_reply(text, *, evidence_id, search_id, now, authenticated=False,
                 requested_fields=(), schedule_requested=False):
    result = {"flags": {}, "values": {}, "preference": None, "review": False}
    if not authenticated or not evidence_id or not search_id or not utc(now):
        result["review"] = True
        return result
    t = normalized(text)
    if not t:
        result["review"] = True
        return result
    flags = result["flags"]
    if re.search(r"\b(?:no me (?:escriban|escribas|contacten|contactes)|no quiero mas mensajes|denme de baja|stop)\b", t):
        flags["contact_allowed"] = False
        return result
    if re.search(r"\b(?:ya no me interesa|ya no quiero visitar|me arrepenti|cancelemos la visita|no quiero seguir con la visita|no voy a visitar)\b", t):
        flags["status"] = "cancelled"
        return result
    if re.search(r"\b(?:prefiero (?:firmar )?(?:en )?papel|prefiero (?:una )?orden fisica|firmar presencialmente|firmo en papel)\b", t):
        flags["signature_mode"] = "physical"
        return result
    if re.search(r"\b(?:no abro enlaces|no abro links|no quiero firmar (?:digitalmente|por internet)|no confio en (?:el enlace|los enlaces|el link))\b", t):
        flags["signature_mode"] = "declined"
        return result
    if re.search(r"\b(?:no (?:quiero|deseo|voy a) (?:dar|enviar|compartir|entregar) (?:mi )?(?:rut|correo|datos)|para que necesitan (?:mi )?rut|por que me piden (?:mi )?rut|no doy mi rut)\b", t):
        flags["data_collection_declined"] = True
        return result
    if re.search(r"\b(?:ya estoy coordinando con (?:el|la) (?:ejecutiv[oa]|asesor[oa])|ya hable con (?:el|la) ejecutiv[oa])\b", t):
        flags["human_takeover"] = True
        return result

    # A third-party mention, conflicting correction, or hypothetical statement
    # is not a verified identity update. Never capture codes or other numbers.
    if re.search(r"\b(?:de mi (?:espos[oa]|pareja|herman[oa]|hij[oa]|madre|padre|amig[oa])|el rut de|correo de|no es mi|no es el mio|equivocado|creo que|por ejemplo|de otra persona)\b", t):
        result["review"] = True
        return result
    values = result["values"]
    fields = set(requested_fields)
    for field, pattern, label in (("rut", RUT, r"\b(?:mi )?rut\b"),
                                  ("email", EMAIL, r"\b(?:mi )?(?:correo|email|mail)\b")):
        matches = list(dict.fromkeys(x.group().strip() for x in pattern.finditer(str(text))))
        if len(matches) > 1:
            result["review"] = True
        elif len(matches) == 1 and (re.search(label, t) or
                (field in fields and str(text).strip() == matches[0])):
            if valid_client_field(field, matches[0]):
                values[field] = matches[0]
            else:
                result["review"] = True
    # Compact RUT is accepted only as the entire requested reply, or an
    # explicit self-identification. Never scan arbitrary numeric strings.
    if "rut" not in values and not list(RUT.finditer(str(text))):
        compact = re.fullmatch(r"\s*(?:mi rut(?: es)?\s*[:=]?\s*)?(\d{7,8}[\dKk])\s*", str(text), re.I)
        if compact and ("rut" in fields or re.search(r"\bmi rut\b", t)):
            raw = compact.group(1).upper()
            if valid_client_field("rut", raw):
                values["rut"] = raw[:-1] + "-" + raw[-1]
            else:
                result["review"] = True
    match = NAME.search(str(text))
    if match:
        name = match.group(1).strip()
        if valid_client_field("nombre", name):
            values["nombre"] = name
        else:
            result["review"] = True
    elif "nombre" in fields and valid_client_field("nombre", str(text).strip()):
        # Bare names are ambiguous ("Buenos días", "Muchas gracias"). Require
        # explicit self-identification rather than guessing from words.
        result["review"] = True

    if re.search(r"\b(?:no puedo|no me acomoda|no me sirve|excepto|menos|antes podia|ya no puedo|tal vez|quizas|depende|creo que|solo esta semana|esta vez)\b", t):
        if re.search(rf"\b(?:{DAYS}|manana|tarde|hora|horario)\b", t):
            result["review"] = True
            result["preference_invalidated"] = True
        return result
    base = {"search_id": search_id, "verified": True, "evidence_id": evidence_id}
    if schedule_requested and re.fullmatch(r"(?:me acomoda |puedo )?(?:cualquier dia(?: y horario)?|cualquier horario|cuando pueda el propietario|tengo disponibilidad completa)(?: gracias)?", t):
        # "cualquier horario" alone does not establish day flexibility.
        if t.endswith("cualquier horario"):
            result["review"] = True
        else:
            result["preference"] = dict(base, kind="flexible")
        return result
    if re.search(r"\b(?:este|proximo|pasado|manana mismo|hoy|manana a las)\b", t):
        result["review"] = True  # Exact-date resolution still requires a verified calendar parser.
        result["preference_invalidated"] = True
        return result
    days = list(dict.fromkeys(re.findall(rf"\b({DAYS})(?:s)?\b", t)))
    times = []
    for pattern, label in ((r"\b(?:por la manana|en la manana|am)\b", "mañana"),
                           (r"\b(?:por la tarde|en la tarde|pm)\b", "tarde")):
        if re.search(pattern, t):
            times.append(label)
    recurring = bool(re.search(r"\b(?:todos los|los|cada)\s+(?:"+DAYS+r")s?\b", t))
    if days and times and recurring and (schedule_requested or re.search(r"\b(?:puedo|me acomoda|disponibilidad|visitar)\b", t)):
        # Avoid converting disjoint day/time pairs into a cross-product.
        if len(days) > 1 and len(times) > 1:
            result["review"] = True
        else:
            result["preference"] = dict(base, kind="recurring",
                days=[DAY_ALIASES.get(x,x) for x in days], time_ranges=times)
    elif days or times:
        result["review"] = True
    return result


def owner_reply_action(text, *, correlated=False, unique_open_request=False,
                       operation=None, single_question=False, clarification_sent=False):
    """Plan one response to a current correlated owner inquiry. Never sends."""
    if not correlated or not unique_open_request:
        return {"status": "review", "action": "MANUAL_REVIEW"}
    t = normalized(text)
    if re.search(r"\b(?:no me (?:escriba[n]?|contacte[n]?|llame[n]?) mas|no quiero mas mensajes|stop|denme de baja)\b", t):
        return {"status": "review", "action": "SUPPRESS_OWNER_CONTACT"}
    # A changed price is an exception, including an otherwise affirmative reply.
    if re.search(r"\b(?:cambio el precio|cambie el precio|subio el precio|bajo el precio|nuevo precio)\b", t):
        return {"status": "price_changed", "action": "MANUAL_REVIEW"}
    status = owner_reply(text, correlated=True, unique_open_request=True,
                         operation=operation, single_question=single_question)
    if status != "review":
        return {"status": status, "action": "RECORD_VERIFIED_RESPONSE"}
    if re.search(r"\b(?:llamame|llameme|me puede llamar|me puedes llamar|llame cuando)\b", t):
        return {"status": "review", "action": "ALERT_EXECUTIVE"}
    # Clarify only a request to identify the property; never start unrelated
    # conversations or ask twice. A callback about rent/payment stays untouched.
    if re.search(r"\b(?:de que propiedad|de cual propiedad|cual propiedad|de que departamento|de que casa|de cual me (?:habla|hablas)|a cual se refiere|que propiedad es)\b", t):
        return {"status": "review", "action": "MANUAL_REVIEW" if clarification_sent else "CLARIFY_PROPERTY_ONCE"}
    return {"status": "review", "action": "WAIT_OWNER"}
