"""Shared, bounded recognition of affirmative property-visit requests.

Keep this independent of the LLM and of CRM writes. Do not interpret generic
interest, historical visits, quoted speech, refusals or conditional plans as
a new request. Correct only a small explicit vocabulary of observed typos.
"""
import re
import unicodedata

_TYPOS = {
    "visistar": "visitar", "visistarla": "visitarla", "visistarlo": "visitarlo",
    "visitra": "visitar", "visitrala": "visitarla", "visitralo": "visitarlo",
    "visita r": "visitar", "visista": "visita", "visidta": "visita",
    "kiero": "quiero", "qiero": "quiero", "quero": "quiero",
    "gustraia": "gustaria", "intereza": "interesa",
}
_ACTION = (
    r"(?:visitar(?:la|lo)?|(?:ir\s+a\s+)?(?:ver|conocer)(?:la|lo)\b|"
    r"(?:ir\s+a\s+)?(?:ver|conocer)\s+(?:la\s+(?:propiedad|casa)|"
    r"el\s+(?:departamento|depto|inmueble))|"
    r"(?:agendar|coordinar|programar|hacer)\s+(?:(?:una|la)\s+)?visita)"
)
_REQUEST = re.compile(
    r"\b(?:me\s+(?:interesa|gustaria|encantaria)|(?:estoy|sigo)\s+interesad[oa]\s+en|"
    r"tengo\s+interes\s+en|quiero|quisiera|deseo|necesito|puedo|podria|podemos|podriamos)"
    r"\s+" + _ACTION + r"\b"
    r"|\b(?:la|lo)\s+(?:puedo|podria|podemos)\s+(?:visitar|conocer|ver)\b"
    r"|\b(?:cuando|como|que\s+dia)\s+(?:podemos|puedo|podria|se\s+puede)\s+" + _ACTION + r"\b"
    r"|\b(?:se\s+puede|es\s+posible)\s+" + _ACTION + r"\b"
)
_UNSAFE = re.compile(
    r"\b(?:no|nunca|jamas|tampoco|sin|quizas|quiza|tal\s+vez|"
    r"si\s+(?:puedo|pudiera|quisiera|me\s+aprueban|consigo|tuviera|tengo|hubiera)|"
    r"cuando\s+(?:tenga|consiga|pueda)|"
    r"(?:me\s+)?(?:dijo|dice|dijeron|pregunto|preguntaron|comento|comentaron)|"
    r"(?:mi|su)\s+(?:amigo|amiga|hermano|hermana|hijo|hija|esposa|esposo|cliente)|"
    r"supongamos|imagina|ejemplo|broma|sarcasmo|hipoteticamente|"
    r"ya\s+visite|visite\s+ayer|semana\s+pasada|mes\s+pasado|"
    r"antes\s+(?:queria|me\s+interesaba)|solo\s+(?:mirando|cotizando))\b"
)


def normalize_visit_text(message):
    text = "".join(c for c in unicodedata.normalize("NFKD", str(message or "").casefold())
                   if not unicodedata.combining(c))
    text = re.sub(r"https?://\S+|www\.\S+", " ", text)
    text = re.sub(r"\b[a-z]+\b", lambda m: _TYPOS.get(m[0], m[0]), text)
    return re.sub(r"\s+", " ", text).strip()


def explicit_visit_request(message):
    raw = str(message or "")
    if re.search(r'["“”«»]', raw):
        return False
    text = normalize_visit_text(raw)
    if not text or _UNSAFE.search(text):
        return False
    # A visit action attached to an affirmative request, not a bare keyword.
    return bool(_REQUEST.search(text))
