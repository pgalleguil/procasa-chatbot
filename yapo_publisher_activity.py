"""Assignment veto from Yapo's own attributed 'Más anuncios de' section.

Another listing is a commercial risk, not by itself proof of a broker
identity. Preserve the original decision and do not assign until the risk is
resolved; only positively certified duplicates of the same property escape
this particular veto. Never correlate on a person's name across listings.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from broker_identity import normalize_identity_text

ACTIVITY_BLOCK_REASON = "yapo_same_publisher_additional_real_estate_ad"
# The rail extractor records these fields from the detail page itself.
ACTIVITY_FIELDS = (
    "origen", "source_portal", "portal", "listing_id", "seller_profile_id",
    "publicador_visible", "seller_jsonld_name", "contact_name",
    "publisher_field_provenance", "publisher_more_ads",
    "classification.property_activity_audit",
    "yapo_batch_classification.property_activity_audit",
)
# Only fetch the evidence used by the evaluator in list/preview projections.
# The atomic writer reads the full record and CAS-checks ACTIVITY_FIELDS.
ACTIVITY_PROJECTION = {
    **{field: 1 for field in ACTIVITY_FIELDS[:8]},
    **{f"publisher_field_provenance.{field}.{key}": 1
       for field in ("publicador_visible", "seller_jsonld_name", "contact_name")
       for key in ("status", "relationship")},
    **{f"publisher_more_ads.{key}": 1 for key in (
        "status", "publisher_name", "publisher_profile_id", "heading_text", "source",
        "real_estate_listing_ids", "real_estate_listing_cards.listing_id",
        "real_estate_listing_cards.url",
    )},
    **{f"{container}.property_activity_audit.{kind}.listing_id": 1
       for container in ("classification", "yapo_batch_classification")
       for kind in ("duplicates", "distinct")},
}


def _norm(value: Any) -> str:
    return " ".join(normalize_identity_text(value).split())


def _document(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _listing_id(value: Any) -> str:
    value = str(value or "").strip()
    return value if re.fullmatch(r"[0-9]+", value) else ""


def _valid_card(card: dict, listing_id: str) -> bool:
    # Older persisted rails can retain the classified real-estate listing ID
    # and card ID without a URL. The caller has already verified attribution
    # and intersects the card with the rail's real_estate_listing_ids.
    if not listing_id:
        return False
    if not str(card.get("url") or "").strip():
        return True
    try:
        parsed = urlsplit(str(card.get("url") or ""))
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and parsed.hostname in {"www.yapo.cl", "yapo.cl"}
        and parsed.path.startswith("/bienes-raices")
        and parsed.path.rstrip("/").rsplit("/", 1)[-1] == listing_id
    )


def detect_yapo_publisher_activity(document: dict) -> dict | None:
    """Return auditable extra-ad evidence, including when profile ID is absent."""
    portal = str(document.get("origen") or document.get("source_portal")
                 or document.get("portal") or "").strip().lower()
    if portal != "yapo":
        return None
    current_id = _listing_id(document.get("listing_id"))
    rail = _document(document.get("publisher_more_ads"))
    if (not current_id or rail.get("status") != "extracted"
            or rail.get("source") != "yapo_detail_html:more_ads_heading_nearest_listing_scope"):
        return None
    publisher = _norm(rail.get("publisher_name"))
    if not publisher or _norm(rail.get("heading_text")) != f"mas anuncios de {publisher}":
        return None

    rail_profile = str(rail.get("publisher_profile_id") or "").strip()
    own_profile = str(document.get("seller_profile_id") or "").strip()
    if rail_profile and own_profile and rail_profile != own_profile:
        return None
    provenance = _document(document.get("publisher_field_provenance"))
    confirmed_name = any(
        _norm(document.get(field)) == publisher
        and _document(provenance.get(field)).get("status") == "confirmed"
        and _document(provenance.get(field)).get("relationship") == "publisher"
        for field in ("publicador_visible", "seller_jsonld_name", "contact_name")
    )
    if not confirmed_name and not (rail_profile and rail_profile == own_profile):
        return None

    raw_ids = rail.get("real_estate_listing_ids")
    if not isinstance(raw_ids, list):
        return None
    ids = {_listing_id(v) for v in raw_ids} - {"", current_id}
    if not ids:
        return None
    cards = rail.get("real_estate_listing_cards")
    if not isinstance(cards, list):
        return None
    # Require a concrete Yapo real-estate card ID, not a raw count, search
    # recommendation, non-property ad, or repeated current listing. A URL
    # is corroborative when present, but older cards may omit it.
    ids &= {
        _listing_id(c.get("listing_id"))
        for c in cards if isinstance(c, dict) and _valid_card(c, _listing_id(c.get("listing_id")))
    }
    if not ids:
        return None

    duplicate_ids, distinct_ids = set(), set()
    for container in ("classification", "yapo_batch_classification"):
        audit = _document(_document(document.get(container)).get("property_activity_audit"))
        for key, target in (("duplicates", duplicate_ids), ("distinct", distinct_ids)):
            entries = audit.get(key)
            if isinstance(entries, list):
                target.update(_listing_id(item.get("listing_id")) for item in entries
                              if isinstance(item, dict))
    # Conflicting distinct/duplicate proofs must remain blocked for review.
    pending_ids = ids - (duplicate_ids - distinct_ids)
    if not pending_ids:
        return None
    return {
        "reason_code": ACTIVITY_BLOCK_REASON,
        "source": rail["source"],
        "heading": rail["heading_text"],
        "current_listing_id": current_id,
        "additional_listing_ids": sorted(pending_ids),
        "distinct_listing_ids": sorted(pending_ids & distinct_ids),
        "attribution": "same_profile_id" if rail_profile and rail_profile == own_profile
                       else "same_detail_publisher_and_heading",
    }


def resolve_yapo_profile_peers(db: Any, documents: list[dict]) -> dict[str, set[str]]:
    """Read other distinct listing IDs for exact Yapo profile IDs in one query.

    Never join by publisher name. All rows come from the real-estate capture
    collection; the result is internal context, not a persisted classifier claim.
    """
    profile_ids = {
        str(d.get("seller_profile_id") or "").strip()
        for d in documents
        if str(d.get("origen") or d.get("source_portal") or d.get("portal") or "").strip().lower() == "yapo"
        and str(d.get("seller_profile_id") or "").strip()
    }
    peers: dict[str, set[str]] = {}
    if not profile_ids:
        return peers
    rows = db["propiedades_captacion"].find(
        {"origen": "yapo", "seller_profile_id": {"$in": sorted(profile_ids)}},
        {"seller_profile_id": 1, "listing_id": 1},
    )
    for row in rows:
        pid = str(row.get("seller_profile_id") or "").strip()
        lid = _listing_id(row.get("listing_id"))
        if pid in profile_ids and lid:
            peers.setdefault(pid, set()).add(lid)
    return peers


def detect_yapo_exact_profile_activity(document: dict, peers: dict[str, set[str]]) -> dict | None:
    """Block historical same-profile ads even without a detail-page rail."""
    if str(document.get("origen") or document.get("source_portal") or document.get("portal") or "").strip().lower() != "yapo":
        return None
    current_id = _listing_id(document.get("listing_id"))
    profile = str(document.get("seller_profile_id") or "").strip()
    if not current_id or not profile:
        return None
    ids = {_listing_id(v) for v in peers.get(profile, set())} - {"", current_id}
    duplicate_ids, distinct_ids = set(), set()
    for container in ("classification", "yapo_batch_classification"):
        audit = _document(_document(document.get(container)).get("property_activity_audit"))
        for key, target in (("duplicates", duplicate_ids), ("distinct", distinct_ids)):
            entries = audit.get(key)
            if isinstance(entries, list):
                target.update(_listing_id(item.get("listing_id")) for item in entries
                              if isinstance(item, dict))
    ids -= duplicate_ids - distinct_ids
    if not ids:
        return None
    return {
        "reason_code": ACTIVITY_BLOCK_REASON,
        "source": "mongodb_exact_yapo_seller_profile_id",
        "current_listing_id": current_id,
        "additional_listing_ids": sorted(ids),
        "distinct_listing_ids": sorted(ids & distinct_ids),
        "attribution": "exact_same_yapo_profile_id",
        "profile_id": profile,
    }
