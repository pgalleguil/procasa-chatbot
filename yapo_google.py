"""Auditoría opcional. Ejecutar python yapo_google.py --apply para consultar."""
import argparse
from datetime import datetime, timezone
import os
import re
import unicodedata
from urllib.parse import urlencode, urlsplit

STATES = {"DUEÑO_SEGURO", "DUEÑO_PROBABLE", "INCIERTO"}
LABELS = {
    "clear": ("Sin señales", "text-secondary"),
    "weak": ("Dudoso", "text-warning"),
    "risk": ("Posible corredor", "text-danger"),
    "unknown": ("Inconcluso", "text-secondary"),
    "pending": ("Sin revisar", "text-secondary"),
}


_YAPO_CLASSIFICATION_STATE_ALIASES = {
    "OWNER_CONFIRMED": "DUEÑO_SEGURO",
    "OWNER_PROBABLE": "DUEÑO_PROBABLE",
    "BROKER_CONFIRMED": "CORREDOR_SEGURO",
    "BROKER_PROBABLE": "CORREDOR_PROBABLE",
    "UNCERTAIN": "INCIERTO",
    "INCONCLUSIVE": "INCIERTO",
    "CORREDOR_CONFIRMED": "CORREDOR_SEGURO",
}
_EMPTY_CLASSIFICATION_STATES = {"", "N/A", "S/I", "NO DISPONIBLE", "NULL", "NONE"}


def _classification_state_for_indicator(value):
    state = str(value or "").strip().upper().replace("DUENO", "DUEÑO")
    state = re.sub(r"[\s-]+", "_", state)
    return _YAPO_CLASSIFICATION_STATE_ALIASES.get(state, state)


def classification_states(document):
    classification = document.get("classification") if isinstance(document.get("classification"), dict) else {}
    batch_classification = (
        document.get("yapo_batch_classification")
        if isinstance(document.get("yapo_batch_classification"), dict) else {}
    )
    details = document.get("details") if isinstance(document.get("details"), dict) else {}

    effective_state = ""
    effective_values = (
        classification.get("effective_state"),
        classification.get("final_state"),
        classification.get("final"),
        classification.get("canonical_final"),
        classification.get("state"),
        document.get("classification_state"),
        details.get("classification_state"),
    )
    for value in effective_values:
        state = _classification_state_for_indicator(value)
        if state not in _EMPTY_CLASSIFICATION_STATES:
            effective_state = state
            break

    batch_state = _classification_state_for_indicator(batch_classification.get("state"))
    if batch_state in _EMPTY_CLASSIFICATION_STATES:
        batch_state = ""
    return effective_state, batch_state


def badge(doc, state, batch):
    if state not in STATES or batch.startswith("CORREDOR"):
        return None
    if "corredor" in str((doc.get("gestion") or {}).get("estado") or "").casefold():
        return None
    audit = doc.get("google_audit")
    audit = audit if isinstance(audit, dict) else {}
    if not audit and (not publisher(doc) or len(publisher(doc).split()) < 2):
        return dict(label="Sin revisar",color="text-secondary",
                    detail="No se envió el nombre a Google porque no permite identificar al anunciante.")
    label, color = LABELS.get(audit.get("result"), LABELS["pending"])
    return dict(label=label, color=color, detail=audit.get("detail") or "Sin consulta completada")


def words(text):
    return re.findall("[a-z]+", unicodedata.normalize("NFKD", text.casefold())
                      .encode("ascii", "ignore").decode())


def publisher(doc):
    details = doc.get("details") if isinstance(doc.get("details"), dict) else {}
    name = (doc.get("publicador_visible") or details.get("publicador_visible")
            or details.get("publicador") or doc.get("publicador")
            or details.get("vendedor_nombre") or doc.get("seller_name") or details.get("seller_name") or "")
    if not isinstance(name, str) or not re.fullmatch(r"[^\W\d_][^\d_]{2,79}", name):
        return ""
    if not all(c.isalpha() or c in " -'’" for c in name):
        return ""
    parts = words(name)
    if len([p for p in parts if len(p) > 1 and p not in {"de","del","la","los"}]) < 2:
        return ""
    if " ".join(parts) in {"sin nombre", "no disponible", "usuario yapo", "sin informacion"}:
        return ""
    return " ".join(name.split())


def evaluate(name, data, state):
    rows = data.get("organic") if isinstance(data, dict) and not data.get("error") else None
    if isinstance(data,dict) and not data.get("error") and data.get("general") and "organic" not in data:
        if data.get("spelling") or str(data["general"].get("results_cnt")) == "0":
            rows = []
    if not isinstance(rows, list) or (not rows and not data.get("general")):
        raise ValueError("Respuesta sin resultados orgánicos válidos")
    exact = " " + " ".join(words(name)) + " "
    matched = False
    sources = set()
    professional = set()
    profiles = set()
    role = re.compile(r"\b(?:corredora? de propiedades|agente inmobiliari[ao]|broker inmobiliari[ao]|"
                      r"asesor[a]? inmobiliari[ao]|broker (?:en|at) capitalizarme|real estate broker)\b")
    ambiguous = False
    foreign = re.compile(r"\b(?:argentina|buenos aires|mexico|espana|colombia|uruguay|peru)\b")
    for row in rows:
        if not isinstance(row, dict) or not row.get("title") or not row.get("link"):
            raise ValueError("Resultado incompleto")
        host = urlsplit(row["link"]).hostname
        if not host:
            raise ValueError("Fuente inválida")
        host = host.removeprefix("www.")
        title = " " + " ".join(words(row["title"])) + " "
        snippet = " " + " ".join(words(row.get("description") or row.get("snippet") or "")) + " "
        if exact not in title and exact not in snippet:
            continue
        if not (host.endswith(".cl") or host == "cl.linkedin.com") or foreign.search(title + snippet):
            ambiguous = True
            continue
        matched = True
        for fragment in (title, snippet):
            if exact not in fragment:
                continue
            before, _, after = fragment.partition(exact)
            adjacent = role.match(after) or any(
                not before[m.end():].strip() for m in role.finditer(before)
            )
            if adjacent:
                sources.add(host)
                if fragment == title:
                    professional.add(host)
                    if title.startswith(exact):
                        profiles.add(host)
            elif re.search(r"\b(?:broker|corredor[a]?|corretaje|propiedades|inmobiliari[ao]s?)\b", fragment):
                ambiguous = True
    parts = [w for w in words(name) if len(w) > 1 and w not in {"de", "del", "la", "los"}]
    risk = len(parts) >= 3 and (bool(profiles) or len(professional) >= 2)
    result = "risk" if risk else "weak" if sources else "clear"
    now = datetime.now(timezone.utc)
    reason = ("Nombre completo y cargo inmobiliario en el título. Posible homónimo." if risk else
              "El nombre figura junto a un cargo inmobiliario. Identidad sin confirmar." if sources else
              "Sin coincidencias inmobiliarias claras. No confirma propiedad.")
    if not matched or (not sources and (ambiguous or data.get("spelling"))):
        result = "unknown"
        reason = "Los resultados no permiten vincular un perfil profesional con este anunciante."
    return dict(query_version=6, result=result, checked_at=now, initial_state=state, sources=sorted(sources),
                detail=f"{now:%d/%m/%Y} · {reason} " + ", ".join(sorted(sources)[:5]))


def lookup(name, *, retry=False):
    import requests
    terms = 'corredor de propiedades Chile' if retry else 'propiedades Chile'
    query = urlencode(dict(q=f'{name} {terms}',
                           gl="cl", cr="countryCL", hl="es", brd_json=1))
    response = requests.post("https://api.brightdata.com/request", timeout=35,
        headers={"Authorization": "Bearer " + os.environ["BRIGHTDATA_API_KEY"]},
        json=dict(zone=os.environ["BRIGHTDATA_SERP_ZONE"], format="raw",
                  url="https://www.google.com/search?" + query))
    response.raise_for_status()
    if not response.content or response.headers.get("x-brd-error"):
        raise ValueError("Bright Data no devolvió resultados válidos")
    return response.json()


def reserve(db):
    from pymongo.errors import DuplicateKeyError
    try:
        db.google_audit_usage.update_one(
            {"_id": datetime.now(timezone.utc).strftime("%Y-%m"), "used": {"$lt": 4500}},
            {"$inc": {"used": 1}}, upsert=True)
        return True
    except DuplicateKeyError:
        return False


def run(db, collection, apply=False, limit=100):
    pending = {"google_audit": {"$exists": False}, "origen": re.compile(r"^(www\.)?yapo(\.cl)?$", re.I)}
    count = 0
    for doc in collection.find(pending).sort("_id", -1):
        effective, batch = classification_states(doc)
        state = effective or batch
        name = publisher(doc)
        if "corredor" in str((doc.get("gestion") or {}).get("estado") or "").casefold():
            continue
        if not badge(doc, state, batch) or not name:
            continue
        if apply:
            if not reserve(db):
                print("Cupo mensual agotado")
                break
            audit = evaluate(name, lookup(name), state)
            collection.update_one({"_id": doc["_id"], **pending}, {"$set": {"google_audit": audit}})
        count += 1
        if count >= limit:
            break
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    from config import Config
    if not Config.MONGO_URI or not 1 <= args.limit <= 100:
        parser.error("Se requiere MONGO_URI y un límite de 1 a 100")
    if args.apply and not all(os.getenv(k) for k in ("BRIGHTDATA_API_KEY", "BRIGHTDATA_SERP_ZONE")):
        parser.error("Configure BRIGHTDATA_API_KEY y BRIGHTDATA_SERP_ZONE")
    from pymongo import MongoClient
    with MongoClient(Config.MONGO_URI) as client:
        db = client[Config.DB_NAME]
        print("Revisados" if args.apply else "Candidatos sin consultar",
              run(db, db[Config.CAPTACION_COLLECTION_NAME],
                  args.apply, args.limit))

FILTER_LABELS = {"reviewed": "Revisados", **{key: value[0] for key, value in LABELS.items()}}


def google_review_query(choice):
    if choice not in FILTER_LABELS:
        return {}
    if choice == "pending":
        condition = {"$nin": ["clear", "weak", "risk", "unknown"]}
    elif choice == "reviewed":
        condition = {"$in": ["clear", "weak", "risk", "unknown"]}
    else:
        condition = choice
    return {
        "google_audit.result": condition,
        "classification.state": {"$in": sorted(STATES)},
        "gestion.estado": {"$not": re.compile("corredor", re.I)},
        "yapo_batch_classification.state": {"$not": re.compile("^(corredor|broker)", re.I)},
        "classification.effective_state": {"$not": re.compile("^(corredor|broker)", re.I)},
    }
