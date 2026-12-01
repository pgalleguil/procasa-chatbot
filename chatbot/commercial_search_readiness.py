"""Conservative search readiness and natural clarification plans.

Read-only classification. No client sends. Portal facts remain attributed to
their source, and different property needs are not silently merged.
"""
import re
from .executive_semantics import plain, ambiguous
from .geo_utils import COMMUNE_OFFICIAL_NAMES

TYPES = {
    "DEPARTAMENTO": r"\b(?:departamentos?|deptos?|monoambiente|studio)\b",
    "CASA": r"\bcasas?\b",
    "TERRENO": r"\b(?:terrenos?|parcelas?|sitios?)\b",
    "OFICINA": r"\boficinas?\b",
    "LOCAL_COMERCIAL": r"\b(?:local(?:es)?(?: comercial(?:es)?)?|galpon(?:es)?)\b",
}
PREFERENCES = {
    "CERCA_METRO": r"\b(?:cerca|cercano|cercania|proximo)\b.{0,35}\bmetro\b",
    "CERCA_COLEGIOS": r"\b(?:cerca|cercano|cercania|proximo)\b.{0,35}\bcolegios?\b",
    "CERCA_UNIVERSIDAD": r"\b(?:cerca|cercano|cercania|proximo)\b.{0,35}\buniversidad(?:es)?\b",
    "CERCA_COMERCIO": r"\b(?:cerca|cercano|cercania|proximo)\b.{0,35}\b(?:mall|comercio|supermercado)\b",
    "SOL_MANANA": r"\bsol (?:en |de |por )?(?:la )?manana\b",
    "POCO_RUIDO": r"\b(?:poco ruido|sin ruido|sector tranquilo|silencioso)\b",
    "ESTACIONAMIENTO": r"\b(?:con|necesito|cuente con|tenga) estacionamiento\b",
    "MASCOTAS": r"\b(?:acepte[n]?|permitan?|admitan?) mascotas?\b",
    "USO_GASTRONOMICO": r"\b(?:restaurante|sushi|fuente de soda|cafeteria)\b",
    "USO_TALLER": r"\b(?:corte laser|carpinteria|taller)\b",
}
def _ref(m):
    return str(m.get("provider_message_id") or m.get("message_id") or m.get("source_event_id") or "")

def _areas(text):
    # Longer official names first; remove contained shorter matches.
    names = []
    for key in sorted(COMMUNE_OFFICIAL_NAMES, key=len, reverse=True):
        if re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", text) and not any(key in n for n in names):
            names.append(key)
    return [COMMUNE_OFFICIAL_NAMES[n] for n in names[:8]]

def _amounts(text):
    # Explicit currencies only. Preserve source rather than converting UF.
    clp = [int(x.replace(".", "")) for x in re.findall(r"\$\s*(\d[\d.]*)", text)]
    uf = [float(x.replace(".", "").replace(",", ".")) for x in re.findall(r"\bUF\s*(\d[\d.]*(?:,\d+)?)", text, re.I)]
    return {k:v for k,v in (("max_price_clp", max(clp, default=0)), ("max_price_uf", max(uf, default=0))) if v > 0}

def _portal_profiles(portal):
    rows = []
    for m in portal:
        raw = str(m.get("content") or "")
        ref = _ref(m)
        op = re.search(r"Tipo de operaci[oó]n:\s*(Alquiler|Arriendo|Venta|Compra)\b", raw, re.I)
        if not ref or not op:
            continue
        operation = "ARRIENDO" if op.group(1).lower() in ("alquiler","arriendo") else "VENTA"
        area = re.search(r"Ubicaciones:\s*(.*?)(?=\s+\[Mensaje del cliente\]|$)", raw, re.I)
        communes = _areas(plain(area.group(1))) if area else []
        for segment in re.split(r"\s+-\s+(?=(?:Departamento|Casa|Terreno/Parcela|Oficina|Local comercial)\s+-)", raw, flags=re.I)[1:]:
            label, _, rest = segment.partition(" - ")
            kinds = [k for k,p in TYPES.items() if re.search(p,plain(label))]
            budget = re.search(r"Presupuesto:\s*(.*?)(?=\s+-\s+(?:Info relevante|Ubicaciones|Tipo de operaci[oó]n|Presupuesto)\s*:|\s+\[Mensaje del cliente\]|$)", rest, re.I)
            if not kinds:
                continue
            d = {"source":"PORTAL", "evidence_refs":[ref], "operation":operation,
                 "property_types":kinds, "comunas":communes}
            if budget:
                d.update(_amounts(budget.group(1)))
                d["budget_reference"] = budget.group(1).strip()[:100]
            feature = re.search(r"Info relevante:\s*(.*?)(?=\s+-\s+Ubicaciones:|\s+\[Mensaje del cliente\]|$)",rest,re.I)
            if feature:
                for noun,key in (("dormitorios?","bedrooms"),("banos?","bathrooms")):
                    span = re.search(r"\b(\d{1,2})(?:\s*-\s*(\d{1,2}))?\s*"+noun,plain(feature.group(1)))
                    if span:
                        d["min_"+key],d["max_"+key]=int(span[1]),int(span[2] or span[1])
            if "necesita credito" in plain(raw):
                d["financing_needed"] = True
            rows.append(d)
    # Duplicate portal requests for the same exact profile should not count twice.
    result = []
    for row in rows:
        comparable = {k:v for k,v in row.items() if k not in ("evidence_refs","source")}
        old = next((x for x in result if {k:v for k,v in x.items() if k not in ("evidence_refs","source")} == comparable), None)
        if old:
            old["evidence_refs"] = list(dict.fromkeys(old["evidence_refs"]+row["evidence_refs"]))
        else:
            result.append(row)
    return result

def build_search_plan(office, portal, customers, agents, observations, *, mismatch=False, active=False, restricted=False, dt):
    profiles = _portal_profiles(portal)
    if restricted or not (active or mismatch):
        return {"status":"NO_BUSQUEDA_ACTIVA", "profiles":profiles,
                "questions_remaining":0, "next_question":None, "evidence_refs":[]}
    from .executive_semantics import intent
    turns = sorted([m for m in list(office)+list(customers) if m.get("actor_type")=="customer" and _ref(m) and dt(m.get("timestamp"))],key=lambda m:dt(m["timestamp"]))
    explicit = {}
    refs = []
    preference = {}
    for m in turns:
        raw = str(m.get("content") or "")
        text = plain(raw)
        if ambiguous(raw):
            continue
        # A volunteered preference is useful, but never infer family status,
        # children, age, nationality or other personal characteristics.
        context = intent(raw) in ("ASK_ALTERNATIVES","SEARCH_UPDATED") or bool(re.search(r"\b(?:busco|busqueda|necesito|requiero|presupuesto|para habilitar|para instalar)\b",text))
        if not context:
            continue
        ref = _ref(m)
        refs.append(ref)
        if re.search(r"\b(?:arrendar|arriendo|alquilar)\b",text) and not re.search(r"\bno (?:busco|quiero) arrendar\b",text):
            explicit["operation"]="ARRIENDO"
        elif re.search(r"\b(?:comprar|compra|venta)\b",text):
            explicit["operation"]="VENTA"
        kinds = [k for k,p in TYPES.items() if re.search(p,text)]
        # Avoid turning a rejected monoambiente into an accepted type.
        if kinds:
            explicit["property_types"]=kinds
        areas = _areas(text)
        if areas:
            explicit["comunas"]=areas
        if re.search(r"\b(?:presupuesto|hasta|maximo|no mas de|puedo pagar)\b",text):
            explicit.update(_amounts(raw))
        for noun,key in (("dormitorios?","bedrooms"),("banos?","bathrooms")):
            span = re.search(r"\b(\d{1,2})(?:\s*(?:-|a)\s*(\d{1,2}))?\s*"+noun,text)
            if span:
                explicit["min_"+key],explicit["max_"+key]=int(span[1]),int(span[2] or span[1])
        for tag,pattern in PREFERENCES.items():
            if re.search(pattern,text) and not re.search(r"\bno (?:necesito|quiero|me interesa)\b",text):
                preference[tag]=ref
    # Overlay an explicit correction on one compatible portal profile only.
    # Multiple different demands remain alternatives and require selection.
    compatible = [p for p in profiles if not explicit.get("operation") or p.get("operation")==explicit["operation"]]
    if explicit.get("property_types"):
        compatible = [p for p in compatible if set(p["property_types"]) & set(explicit["property_types"])]
    if len(compatible)==1:
        criteria={**compatible[0],**explicit}
        refs=list(dict.fromkeys(compatible[0]["evidence_refs"]+refs))
    elif len(compatible)>1:
        criteria=explicit.copy()
    else:
        criteria=explicit.copy()
    criteria["preference_evidence"]=preference
    if not refs:
        refs=list(dict.fromkeys(x[3] for x in observations if x[2] in {"ASK_ALTERNATIVES","SEARCH_UPDATED","ASK_CONTACT","CRITERIOS_PORTAL","ASK_INFO"}))
    missing=[]
    for key,label in (("operation","OPERACION"),("property_types","TIPO"),("comunas","SECTOR")):
        if not criteria.get(key):
            missing.append(label)
    if not (criteria.get("max_price_clp") or criteria.get("max_price_uf")):
        missing.append("PRESUPUESTO")
    if len(compatible)>1:
        missing.insert(0,"ELEGIR_BUSQUEDA")
    # Count actual accepted clarification questions, not generated drafts.
    # A previous human question asking for missing criteria also prevents
    # immediate repetition; no second question while waiting for a reply.
    history = sorted([m for m in agents if _ref(m) and dt(m.get("timestamp"))],key=lambda m:dt(m["timestamp"]))
    clarification = [m for m in history if m.get("source")=="crm_search_clarification_api" and m.get("provider_echo_message_id")]
    count=len({_ref(m) for m in clarification})
    last_customer=max((dt(m["timestamp"]) for m in turns),default=None)
    waiting=bool(clarification and (not last_customer or last_customer<=dt(clarification[-1]["timestamp"])))
    manual_wait = bool(history and last_customer and dt(history[-1]["timestamp"])>last_customer and re.search(r"\b(?:caracteristicas|sector|presupuesto|tope)\b",plain(history[-1].get("content"))) and re.search(r"\b(?:me da|me indica|me cuenta|podria indicar|cual|que sector)\b",plain(history[-1].get("content"))))
    question=None
    status="LISTA_PARA_BUSCAR" if not missing else "FALTAN_DATOS"
    if missing:
        if count>=2:
            status="REVISION_ADMINISTRADOR"
        elif waiting or manual_wait:
            status="ESPERANDO_ACLARACION"
        else:
            # One natural message, grouped essentials; never ask for known
            # data or personal/family details. Optional features are voluntary.
            prompts={"ELEGIR_BUSQUEDA":"cuál de las opciones está buscando primero",
                     "OPERACION":"si busca comprar o arrendar",
                     "TIPO":"qué tipo de propiedad prefiere",
                     "SECTOR":"en qué sector le gustaría encontrarla",
                     "PRESUPUESTO":"hasta qué presupuesto quiere considerar"}
            question="Para buscarle opciones que realmente le sirvan, ¿me cuenta "+", ".join(prompts[x] for x in missing[:-1])+(" y " if len(missing)>1 else "")+prompts[missing[-1]]+"?"
            if count==0:
                question+=" Si hay algo indispensable, como estacionamiento, cercanía al metro o un espacio para su actividad, también lo consideraré."
    return {"status":status,"criteria":criteria,"profiles":profiles,"missing_fields":missing,
            "evidence_refs":refs,"questions_sent":count,"questions_remaining":max(0,2-count),
            "next_question":question,"execution_authorized":False}
