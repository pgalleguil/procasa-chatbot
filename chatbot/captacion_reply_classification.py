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
    "OPPORTUNITY": "Oportunidad",
    "INFO": "Consulta / interés",
    "WRONG_CONTACT": "Contacto equivocado",
    "REPRESENTED": "Ya tiene corredor",
    "CONTACT_LATER": "Interés aplazado",
    "OWNER_AVAILABLE": "Propietario / disponible",
    "REVIEW": "Revisar respuesta",
}

def normalize(text):
    return "".join(c for c in unicodedata.normalize("NFKD", str(text or "").lower())
                   if not unicodedata.combining(c)).strip()

def classify_reply(text):
    """Classify explicit meaning, never assume that available means consent."""
    s = normalize(text)
    if not s:
        return "REVIEW"
    # Opt-out overrides every other signal; not interested is not automatically
    # an opt-out from future communications unless they actually say so.
    if re.search(r"\b(?:no (?:me )?(?:contacten|contactes|escriban|escribas|llamen|llames)|no (?:quiero|deseo) (?:recibir|mas mensajes|que me (?:escriban|contacten|llamen))|(?:dejen|deja) de (?:escribirme|contactarme|llamarme)|darme de baja|elimin(?:a|ar|an|e|en) mi numero|borr(?:a|en) mi numero|no me molesten|no insist(?:an|as)|no me vuelv(?:an|as) a (?:contactar|escribir|llamar))\b|^(?:stop|baja|salir)[.! ]*$", s):
        return "OPT_OUT"
    wrong_contact = bool(re.search(r"\b(?:numero equivocado|se equivocaron de numero|no conozco (?:esa|la) propiedad|no tengo (?:esa|ninguna) propiedad)\b", s))
    # Negation around professional status must not turn into a broker match.
    broker_neg = bool(re.search(r"\b(?:no soy|no somos|no trabajo como|no trabajamos como)\s+(?:un[a]?\s+)?(?:corredor[a]?|broker|agente inmobiliari[oa])\b", s))
    broker_pos = bool(re.search(r"\b(?:soy|somos|trabajo como|trabajamos como)\s+(?:un[a]?\s+)?(?:corredor[a]?|broker|agente inmobiliari[oa])\b|\b(?:soy|somos) (?:de una |de la )?(?:inmobiliaria|oficina de corretaje)\b", s))
    if broker_pos and not broker_neg:
        return "BROKER"
    if wrong_contact:
        return "WRONG_CONTACT"
    # An owner with another agent is not necessarily a broker.
    represented = bool(re.search(r"\b(?:ya )?(?:tengo|tenemos|estoy con|estamos con|trabajo con|trabajamos con)\s+(?:un[a]?\s+|mi\s+|nuestro[a]?\s+)?(?:corredor[a]?|inmobiliaria|agencia)\b|\b(?:tengo|tenemos|firme|firmamos) (?:una? )?(?:exclusividad|contrato de exclusividad)\b", s))
    if re.search(r"\bno\s+(?:tengo|tenemos|estoy con|estamos con|trabajo con|trabajamos con)\s+(?:un[a]?\s+|mi\s+)?(?:corredor[a]?|inmobiliaria|agencia)\b",s):
        represented=False
    unavailable = bool(re.search(r"\b(?:ya (?:se|esta|fue) (?:vendid[oa]|arrendad[oa]|vendio|arrendo)|ya (?:vendi|arrende)|no (?:esta|sigue) disponible|retire el aviso|ya no (?:esta|la vendo|lo vendo|la arriendo|lo arriendo)|(?:propiedad|casa|departamento) (?:vendid[oa]|arrendad[oa]))\b|^(?:vendid[oa]|arrendad[oa])(?:[,.! ]|$)", s))
    negative = bool(re.search(r"\b(?:no me interesa|no estoy interesad[oa]|no nos interesa|no estamos interesad[oa]s|no necesitamos|no necesito|no trabajo con corredores|no trabajamos con corredores|corredores abstenerse|solo trato directo|sin corredores|prefiero vender(?:lo|la)? directamente|no acepto corretaje)\b|^no[, ]+gracias[.! ]*$", s))
    later = bool(re.search(r"\b(?:por ahora no|mas adelante|en otro momento|contact(?:ame|enme|enos) (?:luego|despues|mas adelante)|escrib(?:eme|anme) (?:luego|despues|mas adelante)|por el momento no)\b",s))
    # Avoid positive pattern embedded in a negated sentence.
    positive = bool(re.search(r"\b(?:me interesa (?:su|el|los|que|conversar|hablar|reunirme)|(?:si,? )?estoy interesad[oa]|podemos (?:conversar|reunirnos)|coordinemos|agendemos|cuando podemos (?:hablar|reunirnos)|si,? (?:me interesa|conversemos)|conversemos|hablemos|llamame para conversar)\b|^me interesa[.! ]*$", s))
    info = bool(re.search(r"\b(?:cuanto cobran|cual es (?:la|su) comision|como trabajan|que servicios ofrecen|mas informacion|me pueden explicar|mandame informacion|enviame informacion|envien informacion|trabajan con exclusividad|requieren exclusividad|cual es (?:el|su) costo|que cobran|como funciona)\b", s))
    owner = bool(re.search(r"\b(?:soy (?:(?:el|la) )?(?:duen[oa]|propietari[oa])|es mia|es mio|venta directa|si,? (?:esta|sigue) disponible|(?:esta|sigue) disponible|todavia (?:esta|la tengo|lo tengo))\b", s))
    if re.search(r"\bno soy (?:(?:el|la) )?(?:duen[oa]|propietari[oa])\b",s):
        owner=False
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
        return "CONTACT_LATER"
    if positive:
        return "OPPORTUNITY"
    if info:
        return "INFO"
    if owner:
        return "OWNER_AVAILABLE"
    return "REVIEW"


def classify_thread(messages, *, opt_out=False):
    """Newest first. Terminal no-contact is retained; ordinary acknowledgments
    cannot erase a prior substantive answer. Explicit new refusal overrides interest.
    No change of commercial state or automated message is performed."""
    classifications = [classify_reply(m.get("content") if isinstance(m, dict) else m) for m in messages]
    if opt_out or "OPT_OUT" in classifications:
        return "OPT_OUT", bool(classifications and classifications[0] != "OPT_OUT")
    if not classifications:
        return "REVIEW", False
    if "WRONG_CONTACT" in classifications:
        return "WRONG_CONTACT", classifications[0] != "WRONG_CONTACT"
    latest = classifications[0]
    if latest == "REVIEW":
        # Conflicting explicit clauses must remain for human review; only
        # unambiguous acknowledgements/short neutral answers inherit context.
        raw=messages[0].get("content") if isinstance(messages[0],dict) else messages[0]
        s=normalize(raw)
        if re.search(r"\b(?:pero|aunque|sin embargo)\b",s) or re.search(r"\b(?:no soy|no somos)\s+(?:un[a]?\s+)?(?:corredor[a]?|broker|agente inmobiliari[oa])\b",s):
            return "REVIEW",False
        if not re.fullmatch(r"(?:ok(?:ay)?|oki|vale|gracias|muchas gracias|perfecto|entendido|de acuerdo|si|no|buen[oa]s?)(?:[,.! ]|👍|👌)*",s):
            return "REVIEW",False
        for previous in classifications[1:]:
            if previous != "REVIEW":
                return previous,True
    if latest in ("INFO","OWNER_AVAILABLE"):
        for previous in classifications[1:]:
            if previous in ("NOT_INTERESTED","UNAVAILABLE","BROKER","REPRESENTED","CONTACT_LATER"):
                return latest,False
            if previous=="OPPORTUNITY":
                return "OPPORTUNITY",True
    return latest,False


