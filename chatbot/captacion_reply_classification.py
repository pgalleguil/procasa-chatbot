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
    return bool(re.search(r"\b(?:por (?:el momento|ahora) .{0,35})?(?:estamos |estoy )?(?:vendiendo|vendo|vendemos) (?:la propiedad )?sin (?:un[a]? )?corredor(?:a)?\b",s))

def _non_owner(s):
    return bool(re.search(r"\b(?:no soy (?:el |la )?(?:duen[oa]|propietari[oa])|(?:el|la) (?:duen[oa]|propietari[oa]) es (?:otra persona|otr[oa]|(?:el |la )?(?:sr[a]?\.?|senor[a]?|don|dona)\s+\w+))\b",s))

def _stale_contact(s):
    return bool(re.search(r"\b(?:aviso|anuncio|publicacion) (?:es |esta )?(?:muy )?(?:antigu[oa]|viejo|desactualizad[oa])\b",s)
                and re.search(r"\b(?:no tengo nada (?:ahi|alli|en esa propiedad)|no tengo relacion con (?:esa|la) propiedad)\b",s))

def _disposition_flags(s):
    """Specific stated outcomes; never infer availability from ambiguous phrasing."""
    change_rent=bool(re.search(r'\b(?:ahora (?:la |lo )?(?:arriendo|voy a arrendar|ofrezco en arriendo)|(?:decidi|decidimos|preferi|preferimos) (?:mejor )?arrendar(?:la|lo)?|(?:la|lo) puse en arriendo|(?:cambie|cambiamos) (?:la |lo )?(?:a arriendo|de venta a arriendo)|ya no (?:la |lo )?(?:vendo|vendemos).{0,60}\b(?:arriendo|arrendar))\b',s))
    change_sale=bool(re.search(r'\b(?:ahora (?:la |lo )?(?:vendo|voy a vender)|(?:decidi|decidimos) vender(?:la|lo)?|(?:cambie|cambiamos) (?:la |lo )?(?:a venta|de arriendo a venta)|ya no (?:la |lo )?arriendo.{0,60}\b(?:vendo|vender))\b',s))
    sold=bool(re.search(r'\b(?:ya (?:lo |la )?vendi|(?<!no )lo vendi|(?<!no )la vendi|ya se vendio|(?:ya )?(?:esta|fue) vendid[oa]|(?:propiedad|casa|departamento) vendid[oa])\b|^vendid[oa](?:[,.! ]|$)',s))
    rented=bool(re.search(r'\b(?:ya (?:lo |la )?arrende|(?<!no )lo arrende|(?<!no )la arrende|ya se arrendo|(?:ya )?(?:esta|fue) arrendad[oa]|(?:propiedad|casa|departamento) arrendad[oa])\b|^arrendad[oa](?:[,.! ]|$)',s))
    withdrawn=bool(re.search(r'\b(?:ya no (?:la |lo )?(?:vendo|vendemos|vende|vendera|quiere vender|quieren vender|esta en venta|sigue en venta|arriendo|arrendamos)|(?:me|nos|se) arrepenti(?:mos|eron)? de (?:vender|arrendar)|(?:me|nos|se) arrepintie(?:ron|mos) de (?:vender|arrendar)|(?:decidi|decidimos|decidieron) no (?:vender|arrendar)|retire el aviso|retiramos (?:el aviso|la publicacion)|sacamos (?:el aviso|la publicacion|de venta))\b',s))
    vacation=bool(re.search(r'\b(?:vacaciones|de viaje|fuera del pais|fuera de santiago)\b',s))
    future=bool(re.search(r'\b(?:mas rato|mas adelante|otro dia|otra semana|en (?:una|dos|tres|unas) semanas?|en (?:unos|algunos|un par de) dias|la proxima semana|la otra semana|a la vuelta|de vuelta de vacaciones|cuando (?:vuelva|regrese)|pasando las fiestas|despues de las fiestas|al regreso|en enero|en febrero|en marzo|en abril|en mayo|en junio|en julio|en agosto|en septiembre|en octubre|en noviembre|en diciembre)\b',s))
    request=bool(re.search(r'\b(?:llamame|llamenme|llameme|escribeme|escribanme|escribame|contactame|contactenme|contacteme|llam(?:a|en|e)me|me (?:puedes|pueden|puede) (?:llamar|escribir|contactar)|volvamos a (?:hablar|conversar)|hablamos|conversamos|retomemos|comunicate|comuniquense)\b',s))
    specific_time=bool(re.search(r'\b(?:mañana|manana|hoy|lunes|martes|miercoles|jueves|viernes|sabado|domingo|despues|luego|tarde|noche|a las|\d{1,2}[:.]\d{2})\b',s))
    later=bool(vacation or (request and (future or specific_time)) or future)
    # A different listing is not a confirmed replacement for this property.
    another=bool(re.search(r'\b(?:tengo otr[oa]|otra propiedad|otro departamento|otra casa|otro inmueble)\b',s))
    still_sale=bool(rented and re.search(r'\b(?:pero|igual|aunque)\b.{0,80}\b(?:esta en venta|sigue en venta|lo vendo|la vendo|vendo|venta|vender)\b',s) and not change_rent)
    return {'change_rent':change_rent,'change_sale':change_sale,'sold':sold,'rented':rented,'withdrawn':withdrawn,
        'vacation':vacation,'future':future,'request':request,'later':later,'another':another,'still_sale':still_sale}


def classify_reply(text):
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
    negative = bool(re.search(r"\b(?:no me interesa|no estoy interesad[oa]|no nos interesa|no estamos interesad[oa]s|ya no me interesa|no tengo interes|no tengo mas interes|no necesitamos|no necesito|no trabajo con corredores|no trabajamos con corredores|corredores abstenerse|solo trato directo|sin corredores|prefiero vender(?:lo|la)? directamente|no acepto corretaje)\b|^no[, ]+gracias[.! ]*$", s))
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


def reply_details(text, *, operation=None):
    """Granular Stage-1 interpretation. Labels only: never schedule or send."""
    s=normalize(text);category=classify_reply(text);flags=_disposition_flags(s)
    detail=category;label=LABELS.get(category,"Revisar respuesta")
    if category=="NO_SIGNAL":
        detail,label="ACKNOWLEDGEMENT","Cortesía / acuse de recibo"
    elif category=="WRONG_CONTACT" and _stale_contact(s):
        detail,label="STALE_LISTING_CONTACT","Aviso antiguo · contacto sin vínculo aparente"
    elif category=="NOT_INTERESTED" and _self_selling(s):
        detail,label="SELF_SELLING_NOW","Venta directa por ahora · sin interés confirmado"
    elif category=="REVIEW" and re.search(r"\b(?:no soy|no somos)\s+(?:un[a]?\s+)?(?:corredor[a]?|broker)\b",s):
        detail,label="BROKER_DENIED","Niega ser corredor · verificar"
    elif category=="REVIEW" and _non_owner(s):
        detail,label="THIRD_PARTY_CONTACT","Contacto no propietario · verificar"
    elif category=="BROKER" and re.search(r'\bcanje\b',s):
        detail,label="BROKER_CANJE","Corredor · propone canje"
    elif category=="REPRESENTED":
        detail,label="REPRESENTED","Ya trabaja con un corredor"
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
        if available and not owner:detail,label="AVAILABILITY_ONLY","Disponible · identidad sin confirmar"
        elif owner and not available:detail,label="OWNER_CONFIRMED","Propietario declarado · disponibilidad sin confirmar"
    elif category in ("CONTACT_LATER","OPPORTUNITY"):
        if category=="OPPORTUNITY" and flags["request"] and flags["later"]:
            detail,label="INTEREST_FOLLOWUP","Interés · solicita contacto posterior"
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
    return {"category":category,"detail":detail,"label":label,
            "followup_requested":bool(flags["request"] and flags["later"] and category in ("CONTACT_LATER","OPPORTUNITY")),
            "requires_review":(category=="REVIEW" and detail!="ACKNOWLEDGEMENT") or detail in ("NEW_PROPERTY_REVIEW","STALE_LISTING_CONTACT")}


def conversation_details(messages, *, opt_out=False, operation=None):
    """Main conversation intent and newest-message intent, based on canonical
    inbound turns (newest first). A neutral turn never erases evidence.
    This projection cannot change a commercial ficha, create a management
    credit, authorize contact, or initiate a follow-up.
    """
    messages=list(messages)
    entries=[]
    for m in messages:
        text=m.get("content") if isinstance(m,dict) else m
        detail=reply_details(text,operation=operation)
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
            prior=conversation_details(messages[prior_index:],operation=operation)
            primary={"category":prior["primary_intent"],"detail":prior["primary_detail"],
                     "label":prior["primary_label"],"requires_review":prior["requires_review"],
                     "followup_requested":prior["followup_requested"]}
            primary_id=prior["primary_message_id"] or "";retained=True;review=prior["requires_review"]
        else:
            primary={"category":"NO_SIGNAL","detail":"NO_SIGNAL","label":"Sin respuesta comercial concluyente",
                     "requires_review":False,"followup_requested":False}
            primary_id="";review=False
    elif latest["category"]=="REVIEW":
        # Ambiguous newer wording warrants review but must not erase a confirmed
        # terminal state. A clear changed disposition is handled independently.
        terminal=next(((d,i) for d,i in entries[1:] if d["category"] in ("UNAVAILABLE","NOT_INTERESTED","BROKER","REPRESENTED","OWNER_AVAILABLE","OPPORTUNITY")),None)
        if terminal and terminal[0]["category"] in ("UNAVAILABLE","NOT_INTERESTED","BROKER","REPRESENTED") and not (latest["detail"]=="BROKER_DENIED" and terminal[0]["category"]=="BROKER"):
            primary,primary_id=terminal;retained=True;review=True
    elif latest["category"] in ("INFO","OPPORTUNITY","CONTACT_LATER"):
        # An availability fact cannot be undone by a question, vague interest
        # or a callback. Only a new explicit availability/disposition can do so.
        terminal=next(((d,i) for d,i in entries[1:] if d["category"] in ("UNAVAILABLE","OWNER_AVAILABLE")),None)
        if terminal and terminal[0]["category"]=="UNAVAILABLE":
            primary,primary_id=terminal;retained=True;review=True
        elif latest["category"]=="INFO" or (latest["category"]=="CONTACT_LATER" and latest["followup_requested"]):
            # Like an active lead request, a confirmed opportunity survives
            # a routine question or an explicitly requested scheduling turn.
            prior=next(((d,i) for d,i in entries[1:] if d["category"] in ("OPPORTUNITY","NOT_INTERESTED","BROKER","REPRESENTED","CONTACT_LATER")),None)
            if prior and prior[0]["category"]=="OPPORTUNITY":
                primary,primary_id=prior;retained=True;review=False
                if latest["followup_requested"]:
                    primary=dict(primary,followup_requested=True,detail="INTEREST_FOLLOWUP",label="Interés · solicita contacto posterior")
            elif prior and latest["category"]=="INFO":
                primary,primary_id=prior;retained=True;review=True
    return {"version":2,"primary_intent":primary["category"],"primary_detail":primary["detail"],
            "primary_label":primary["label"],"primary_message_id":primary_id or None,
            "last_turn_intent":"NO_SIGNAL" if latest["detail"]=="ACKNOWLEDGEMENT" else latest["category"],
            "last_turn_detail":latest["detail"],"last_turn_label":latest["label"],
            "last_message_id":latest_id or None,"message_count":len(entries),
            "retained_prior":retained,"requires_review":bool(review),
            "followup_requested":bool(primary.get("followup_requested") and not review and primary["category"]!="OPT_OUT")}


def classify_thread(messages, *, opt_out=False):
    summary=conversation_details(messages,opt_out=opt_out)
    # Preserve the legacy admin-test sentinel for neutral-only conversations.
    intent=summary["primary_intent"]
    return ("REVIEW" if intent=="NO_SIGNAL" else intent),summary["retained_prior"]
