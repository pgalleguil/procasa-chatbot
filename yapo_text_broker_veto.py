"""Yapo pre-assignment textual brokerage protection, independent of old labels.
A positive result is a review veto, not a legal identity determination.
"""
from __future__ import annotations

import re
import unicodedata
from html import unescape

TEXT_BLOCK_REASON = "yapo_explicit_brokerage_text"
TEXT_FIELDS = ("title","titulo","description","descripcion","details.title",
               "details.titulo","details.description","details.descripcion")
TEXT_PROJECTION = {field:1 for field in TEXT_FIELDS}

_NEGATED = re.compile(r"\b(?:no|sin|nunca|abstenerse|exento|exenta|libre de|directo con (?:el|la) dueno|de un tercero|compre a|compre con|anteriormente|cerca de|a pasos de|al lado de|frente a|junto a|construido por|desarrollado por)\b")
_RULES = (
    ("TEXT_BROKERAGE_FEE", re.compile(
        r"\b(?:comision(?:es)?|honorarios)\s+(?:(?:de|del|por|oficina)\s+){0,3}(?:corredor(?:a)?|corretaje|intermediacion inmobiliaria)\b"
        r"|\b(?:comision(?:es)?|honorarios)\s*(?:de|del|:)?\s*\d+(?:[.,]\d+)?\s*%\s*(?:\+|mas)\s*iva\b"
        r"|\b\d+(?:[.,]\d+)?\s*%\s*(?:(?:de|por)\s+)?(?:comision|honorarios)\s*(?:(?:de|del|por)\s+)?(?:corredor(?:a)?|corretaje|\+\s*iva|mas\s+iva)\b"
        r"|\b\d+(?:[.,]\d+)?\s*%\s*(?:\+|mas)\s*iva\b.{0,40}\b(?:comision|honorarios)\s*(?:(?:de|del|por)\s+)?(?:corredor(?:a)?|corretaje)\b"
    )),
    ("TEXT_BROKER_CONTACT", re.compile(
        r"\b(?:contacto|contactar|contactarse|comunicarse|consultas)\s+(?:(?:por|via|al|con|de|del|la|el|telefono|whatsapp|whapp|wsp|wasap|whats app)\s+){1,7}(?:corredor(?:a)?|corretaje|agente inmobiliari[oa])\b"
    )),
    ("TEXT_BROKER_ROLE", re.compile(
        r"\b(?:soy|somos)\s+(?:(?:un|una|el|la)\s+)?(?:corredor(?:a)?(?:\s+de\s+propiedades)?|agente inmobiliari[oa]|asesor(?:a)? inmobiliari[oa])\b"
        r"|\b(?:ofrezco|ofrecemos|brindamos|prestamos)\s+(?:servicios?\s+)?(?:de\s+)?(?:corretaje|intermediacion inmobiliaria)\b"
    )),
    ("TEXT_COMMERCIAL_SIGNATURE", re.compile(
        r"^(?:vende|arrienda|comercializa|gestiona|publica)\s+(?:[a-z0-9]+\s+){1,4}(?:propiedades|corretaje|inmobiliaria|corredores|corredoras)\b"
        r"|\b(?:[a-z0-9]+\s+){1,4}(?:propiedades|corretaje|inmobiliaria)\s+(?:vende|arrienda|comercializa|gestiona)\b"
    )),
)

def _value(doc, field):
    for part in field.split("."):
        if not isinstance(doc,dict):return ""
        doc=doc.get(part)
    return doc if isinstance(doc,str) else ""

def _norm(value):
    return "".join(c for c in unicodedata.normalize("NFKD",value.casefold()) if not unicodedata.combining(c))

def detect_yapo_text_broker_evidence(doc):
    portal=str(doc.get("origen") or doc.get("source_portal") or doc.get("portal") or "").strip().lower()
    if portal not in {"yapo","yapo.cl"}:return None
    seen=set()
    findings=[]
    for field in TEXT_FIELDS:
        raw=_value(doc,field)
        if not raw or raw in seen:continue
        seen.add(raw)
        raw=re.sub(r"<(?:br\b[^>]*|/p|/div|/li)>","\n",unescape(raw),flags=re.I)
        raw=re.sub(r"<[^>]*>"," ",raw)
        for part in re.split(r"[\r\n;!?]+|(?<!\d)\.(?=\s|$)",raw):
            text=" ".join(_norm(part).split())
            if not text or _NEGATED.search(text):continue
            for code,rx in _RULES:
                match=rx.search(text)
                if match:
                    findings.append({"rule_id":code,"field":field,"excerpt":match.group(0)[:180]})
                    if len(findings)>=8:return {"reason_code":TEXT_BLOCK_REASON,"evidence":findings}
    return {"reason_code":TEXT_BLOCK_REASON,"evidence":findings} if findings else None
