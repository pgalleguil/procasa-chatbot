from __future__ import annotations

import pytest
from mongomock import MongoClient

from scrapers.scraper_yapo.apply_operational_batch_v18 import VERSION, apply_active_rows, build_set_payload


def row(state="CORREDOR_SEGURO", **overrides):
    classification = {
        "state": state,
        "classification_filter": "2_MULTIPLE_PUBLISHER_ADS",
        "classifier_version": VERSION,
        "commercial_route": "CANJE",
        "reason": "evidencia V18",
        "evidence": ["perfil exacto y dos inmuebles distintos"],
        "confidence": 0.98,
        "deepseek_call_executed": False,
        "property_activity_audit": {"distinct": [{"listing_id": "30000002"}], "duplicate_count": 1},
        "decisive_listing_ids": ["30000002"],
        "decisive_ads_source": "publisher_more_ads",
        "classification_rule_ids": ["V18_F2_DISTINCT_PROPERTY"],
        "distinct_property_metadata_incomplete": False,
        "assignment_ready": False,
        "exclude_from_assignment": True,
    }
    classification.update(overrides.pop("classification", {}))
    return {
        "listing_id": "30000001", "batch_id": "pilot", "processed_at": "2026-12-03T00:00:00Z",
        "classification": classification,
        "images": ["https://img.yapo.cl/first.jpg", "https://img.yapo.cl/second.jpg"],
        **overrides,
    }


def apply_set(document, values):
    for path, value in values.items():
        target = document
        parts = path.split(".")
        for key in parts[:-1]:
            target = target.setdefault(key, {})
        target[parts[-1]] = value


def test_v18_persists_machine_classification_and_activity_evidence_without_touching_crm_work():
    client = MongoClient()
    collection = client.URLS.propiedades_captacion
    existing = {
        "_id": "listing-1", "classification": {"old_custom_flag": "retain"},
        "gestion": {"notas": ["contacto anterior"]}, "asignacion": {"ejecutivo": "keep"},
        "images": ["https://img.yapo.cl/old.jpg", "https://img.yapo.cl/old2.jpg"],
    }
    collection.insert_one(existing)

    values, manual, visible = build_set_payload(existing, row())
    collection.update_one({"_id": existing["_id"]}, {"$set": values}, upsert=False)
    actual = collection.find_one({"_id": existing["_id"]})

    assert not manual and visible == "CORREDOR_SEGURO"
    assert actual["classification"]["state"] == "CORREDOR_SEGURO"
    assert actual["classification"]["effective_state"] == "CORREDOR_SEGURO"
    assert actual["classification"]["final"] == "BROKER_CONFIRMED"
    assert actual["classification"]["classifier_version"] == VERSION
    assert actual["classification"]["old_custom_flag"] == "retain"
    assert actual["classification"]["property_activity_audit"]["distinct"][0]["listing_id"] == "30000002"
    assert actual["yapo_batch_classification"]["decisive_listing_ids"] == ["30000002"]
    assert actual["yapo_batch_classification"]["decisive_ads_source"] == "publisher_more_ads"
    assert actual["yapo_batch_classification"]["classification_rule_ids"] == ["V18_F2_DISTINCT_PROPERTY"]
    assert actual["images"] == [] and actual["image_urls"] == [] and actual["main_image_url"] == ""
    assert actual["gestion"] == existing["gestion"]
    assert actual["asignacion"] == existing["asignacion"]


def test_manual_classification_and_crm_fields_stay_visible_while_v18_snapshot_updates():
    existing = {
        "classification": {
            "state": "INCIERTO", "classification_filter": "manual_review",
            "source": "human_review", "human_confirmed": True, "review_note": "decision humana",
        },
        "classification_filter": "manual_review", "commercial_route": "CAPTACION",
        "manual_review": {"approved": True}, "images": ["https://img.yapo.cl/old.jpg"],
    }
    values, manual, visible = build_set_payload(existing, row("CORREDOR_SEGURO"))

    assert manual and visible == "INCIERTO"
    assert "classification.state" not in values
    assert "classification_filter" not in values
    assert values["yapo_batch_classification.state"] == "CORREDOR_SEGURO"
    assert values["images"] == ["https://img.yapo.cl/first.jpg"]
    assert values["main_image_url"] == "https://img.yapo.cl/first.jpg"


def test_uncertain_keeps_only_first_https_image_and_non_uncertain_clears_photo_fields():
    existing = {"images": ["https://img.yapo.cl/old.jpg", "https://img.yapo.cl/old2.jpg"]}
    uncertain, _, visible = build_set_payload(existing, row("INCIERTO"))
    broker, _, _ = build_set_payload(existing, row("CORREDOR_PROBABLE"))

    assert visible == "INCIERTO"
    assert uncertain["images"] == ["https://img.yapo.cl/first.jpg"]
    assert uncertain["image_urls"] == ["https://img.yapo.cl/first.jpg"]
    assert uncertain["main_image_url"] == "https://img.yapo.cl/first.jpg"
    assert broker["images"] == [] and broker["image_urls"] == [] and broker["main_image_url"] == ""


def test_invalid_or_ai_classification_is_rejected_before_a_write():
    existing = {}
    with pytest.raises(ValueError, match="clasificador V18"):
        build_set_payload(existing, row(classification={"classifier_version": "V17", "state": "INCIERTO"}))
    with pytest.raises(ValueError, match="llamada de IA"):
        build_set_payload(existing, row(classification={"deepseek_call_executed": True}))
    with pytest.raises(ValueError, match="Estado automático"):
        build_set_payload(existing, row(classification={"state": "AD_REMOVED"}))


def test_batch_writer_updates_only_exact_active_ids_and_never_touches_removed_documents():
    client = MongoClient()
    collection = client.URLS.propiedades_captacion
    active = {
        "_id": "active", "listing_id": "30000001", "batch_id": "pilot",
        "source_portal": "yapo", "availability_status": "ACTIVO", "classification": {},
    }
    removed = {
        "_id": "removed", "listing_id": "30000002", "batch_id": "pilot",
        "source_portal": "yapo", "availability_status": "DESACTIVADO",
        "classification": {"state": "AD_REMOVED"}, "images": ["https://img.yapo.cl/keep.jpg"],
    }
    collection.insert_many([active, removed])

    stats = apply_active_rows(
        collection, "pilot", {"30000001": active}, {"30000001"},
        {"30000001": row()},
    )

    assert stats["matched"] == 1 and stats["modified"] == 1
    assert collection.count_documents({}) == 2
    assert collection.find_one({"_id": "removed"}) == removed
    assert collection.find_one({"_id": "active"})["yapo_batch_classification"]["classifier_version"] == VERSION
