"""Read both broker registers directly. No auxiliary key/event collections needed.

Only exact, attributable identity matches are decisive. The legacy national
collection still contains team entries until the separate CRM migration runs.
"""
from collections import defaultdict
from broker_registry import normalize_publisher, normalize_phone
from .classifier_rules import _confirmed_identity_values

NATIONAL = "broker_identities"
TEAM = "broker_team_registry"
BLOCKED_NAMES = {"particular", "propietario", "dueno", "dueña", "duena",
                 "corredor", "corredora", "propiedades", "inmobiliaria",
                 "usuario", "sin nombre", "test", "prueba", "zz prueba propiedades"}
PUBLIC_SOURCES = {"OFFICIAL_BROKER_WEBSITE", "PUBLIC_PORTAL_DIRECTORY",
                  "PUBLIC_COMMERCIAL_IDENTITY", "SERNAC_DIRECTORY", "BUSINESS_WEBSITE",
                  "ACOPROT", "ACOP_V", "COPROCH", "YAPO_PUBLIC_BUSINESS_PROFILE",
                  "YAPO_PUBLIC_BUSINESS_LISTING", "PORTAL_STRUCTURE",
                  "CATALOG_UAF", "CATALOG_PUBLIC_BUSINESS_DIRECTORY"}


def _items(value):
    return value if isinstance(value, (list, tuple)) else [value] if value else []


def _safe_name(value, *, public_brand=False):
    name = normalize_publisher(value)
    if not name or name in BLOCKED_NAMES or "prueba" in name.split():
        return ""
    if len(name.split()) == 1 and not public_brand:
        return ""  # a first name alone is not a verified identity
    return name


def build_registry_index(national, team):
    index = defaultdict(list)
    for collection, records in ((NATIONAL, national), (TEAM, team)):
        for doc in records:
            if doc.get("active") is not True or doc.get("entity_type", "BROKER") != "BROKER":
                continue
            ref = str(doc.get("_id") or "")
            if not ref:
                continue
            sources = set(_items(doc.get("confirmation_sources"))) | {doc.get("last_source")}
            public_brand = collection == NATIONAL and bool(sources & PUBLIC_SOURCES)
            names = [doc.get("canonical_name"), doc.get("normalized_name"), doc.get("name"),
                     doc.get("nombre"), *_items(doc.get("aliases"))]
            for name in names:
                key = _safe_name(name, public_brand=public_brand)
                if key:
                    index[("NAME", key)].append((collection, ref))
            for profile in _items(doc.get("portal_profiles")):
                if not isinstance(profile, dict) or str(profile.get("portal") or "").casefold() != "yapo":
                    continue
                pid = str(profile.get("profile_id") or "").strip()
                if pid.isdigit():
                    index[("PROFILE", pid)].append((collection, ref))
            if collection == TEAM or "EXECUTIVE" in sources:
                for value in [doc.get("phone"), doc.get("telefono"), doc.get("phone_normalized"), *_items(doc.get("phones"))]:
                    phone = normalize_phone(value)
                    if len(phone) == 11 and phone.startswith("56"):
                        index[("PHONE", phone)].append((collection, ref))
    return index


def resolve_rows(rows, index):
    output = []
    for row in rows:
        keys = []
        profile = str(row.get("seller_profile_id") or "").strip()
        if profile.isdigit():
            keys.append(("PROFILE", profile))
        # A visible contact button is not a phone number. Use only contact
        # data already legitimately extracted and attributed to the publisher.
        if row.get("contact_phone_data_available") is True:
            phone = normalize_phone(row.get("contact_phone"))
            if len(phone) == 11 and phone.startswith("56"):
                keys.append(("PHONE", phone))
        for value in _confirmed_identity_values(row).values():
            name = _safe_name(value, public_brand=True)
            if name:
                keys.append(("NAME", name))
        hits = {kind: set() for kind in ("PROFILE", "PHONE", "NAME")}
        for kind, value in keys:
            hits[kind].update(index.get((kind, value), []))
        # Exact profile wins over a name. A conflicting phone or multiple
        # same-strength identities is explicitly routed to review.
        decisive = hits["PROFILE"] or hits["PHONE"] or hits["NAME"]
        conflict = len(decisive) > 1 or bool(hits["PROFILE"] and hits["PHONE"] and not (hits["PROFILE"] & hits["PHONE"]))
        source, ref = next(iter(decisive)) if decisive and not conflict else ("", "")
        kind = "PROFILE" if hits["PROFILE"] else "PHONE" if hits["PHONE"] else "NAME"
        output.append({"available": True, "matched": bool(ref), "conflict": conflict,
                       "match_type": "EXACT_" + kind if ref else "",
                       "entity_type": "BROKER" if ref else "", "active": bool(ref),
                       "registry_collection": source, "registry_identity_id": ref})
    return output


def read_registry(db, rows):
    projection = {"_id": 1, "entity_type": 1, "active": 1, "canonical_name": 1,
                  "normalized_name": 1, "aliases": 1, "name": 1, "nombre": 1,
                  "confirmation_sources": 1, "last_source": 1, "portal_profiles": 1,
                  "phone": 1, "telefono": 1, "phone_normalized": 1, "phones": 1}
    national = list(db[NATIONAL].find({"active": True}, projection))
    team = list(db[TEAM].find({"active": True}, projection))
    return resolve_rows(rows, build_registry_index(national, team)), {
        "national_records": len(national), "team_records": len(team),
        "collections": [NATIONAL, TEAM]}
