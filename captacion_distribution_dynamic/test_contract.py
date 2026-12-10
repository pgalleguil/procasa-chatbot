from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import mongomock
from bson import ObjectId

import api_captacion
import captacion_distribution
from captacion_distribution_dynamic.service import DynamicDistributionService


def _candidate(listing_id: str, batch: str = "batch-a", *, commune: str = "macul") -> dict:
    now = datetime.now(timezone.utc)
    return {
        "_id": ObjectId(), "listing_id": listing_id, "origen": "yapo", "batch_id": batch,
        "comuna_slug": commune, "created_at": now, "pipeline_complete": True,
        "processing_state": "CLASSIFIED", "availability_status": "ACTIVO",
        "availability_checked_at": now, "html_validation_status": "OK", "filter_status": "PASA",
        "classification": {"state": "DUEÑO_SEGURO", "source": "rules", "version": "V18.1"},
        "gestion": {"estado": "NUEVO", "ejecutivo_id": None},
    }


def _agents(db):
    rows = []
    for name in ("Executive A", "Executive B"):
        oid = ObjectId()
        row = {"_id": oid, "nombre": name, "rol": "agente", "is_active": True,
               "comunas_interes_norm": ["macul"]}
        db["usuarios"].insert_one(row)
        rows.append(row)
    return rows


def test_canonical_preview_is_scoped_to_selected_portal_ids_batches_and_communes():
    db = mongomock.MongoClient()["dynamic_distribution"]
    _agents(db)
    docs = [_candidate("11"), _candidate("12"), _candidate("13", "batch-b"),
            _candidate("14", "batch-a", commune="nunoa")]
    db["propiedades_captacion"].insert_many(docs)
    before = list(db["propiedades_captacion"].find({}, {"listing_id": 1, "gestion": 1}))

    with (
        patch.object(api_captacion, "get_db", return_value=db),
        patch.object(api_captacion, "_distribution_open_workloads", return_value={}),
        patch.object(api_captacion, "active_workable_backlogs", return_value={}),
        patch.object(api_captacion, "phone_learning_global_lookup_enabled", return_value=False),
        patch.object(api_captacion, "resolve_broker_identity", return_value=None),
        patch.object(api_captacion, "_has_broker_identity", return_value=False),
        patch.object(api_captacion, "can_assign_property", return_value={"assignment_ready": True,
                                                                          "assignment_block_reasons": []}),
    ):
        result = api_captacion.distribute_sourced_leads(
            dry_run=True, candidate_portal="yapo", candidate_listing_ids=["11", "12", "13", "14"],
            candidate_batch_ids=["batch-a"], candidate_classifications=["DUEÑO_SEGURO"],
            candidate_communes=["macul"], batch_size=2, max_per_agent=1,
        )

    assert {row["listing_id"] for row in result["selected_preview"]} == {"11", "12"}
    assert len({row["executive_id"] for row in result["selected_preview"]}) == 2
    after = list(db["propiedades_captacion"].find({}, {"listing_id": 1, "gestion": 1}))
    assert before == after  # canonical dry_run is read-only


def test_explicit_empty_scope_never_falls_back_to_global_pool():
    with patch.object(api_captacion, "get_db", side_effect=AssertionError("DB must not be queried")):
        result = api_captacion.distribute_sourced_leads(
            dry_run=True, candidate_portal="yapo", candidate_listing_ids=[],
            candidate_batch_ids=["batch-a"], batch_size=1,
        )
    assert result["candidate_scope_empty"] is True
    assert result["selected_preview"] == []


def test_dynamic_preview_token_is_durable_session_bound_and_single_use():
    db = mongomock.MongoClient()["dynamic_distribution"]
    _agents(db)
    doc = _candidate("21")
    db["propiedades_captacion"].insert_one(doc)

    def canonical(**kwargs):
        if kwargs["dry_run"]:
            return {"selected_preview": [{"listing_id": "21", "executive_id": "exec-a",
                    "executive": "Executive A", "portal": "yapo", "classification": "DUEÑO_SEGURO"}],
                    "eligible_found": 1}
        db["propiedades_captacion"].update_one(
            {"listing_id": "21", "origen": "yapo"},
            {"$set": {"gestion.ejecutivo_id": "exec-a"}},
        )
        return 1

    service = DynamicDistributionService(
        db, canonical, lambda user: user.get("rol") == "agente",
        max_per_agent=2, max_total=10, availability_hours=24, preview_seconds=300,
    )
    service.module.catalog.discover = lambda portal, days=14: [{"_id": "batch-a"}]
    service.module.catalog.resolve = lambda portal, batches, days=14: {
        "portal": portal, "ids": ["21"], "unique_count": 1, "batch_memberships": 1,
        "batches": [{"batch": "batch-a", "scope": "MONGO_ASSOCIATED_ONLY", "ids": 1}],
    }
    preview = service.preview(
        portal="yapo", batches=["batch-a"], days=14, states=["DUEÑO_SEGURO"],
        communes=[], total=2, per_agent=1, target_executive_id=None,
        actor_id="admin-1", session_fingerprint="session-1",
    )
    assert preview["token"], preview
    stored = db["captacion_distribution_dynamic_plans"].find_one({"status": "PREPARED"})
    assert stored and stored["listing_ids"] == ["21"]
    assert "classification_document" not in stored["snapshots"]["21"]
    assert db["propiedades_captacion"].find_one({"listing_id": "21"})["gestion"].get("ejecutivo_id") is None

    try:
        service.confirm(token=preview["token"], actor_id="admin-1", session_fingerprint="other-session")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("A preview token must be tied to the original session")

    confirmed = service.confirm(token=preview["token"], actor_id="admin-1", session_fingerprint="session-1")
    assert confirmed["complete"] is True
    assert confirmed["confirmed_listing_ids"] == ["21"]
    assert db["propiedades_captacion"].find_one({"listing_id": "21"})["gestion"]["ejecutivo_id"] == "exec-a"
    try:
        service.confirm(token=preview["token"], actor_id="admin-1", session_fingerprint="session-1")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("A preview token must be single-use")


def test_final_yapo_guard_rejects_availability_change_at_atomic_write():
    db = mongomock.MongoClient()["dynamic_distribution"]
    executive = {"_id": ObjectId(), "rol": "agente", "is_active": True}
    db["usuarios"].insert_one(executive)
    doc = _candidate("31")
    db["propiedades_captacion"].insert_one(doc)
    stored_doc = db["propiedades_captacion"].find_one({"listing_id": "31"})
    snapshot = {"availability_checked_at": stored_doc["availability_checked_at"],
                "classification_state": "DUEÑO_SEGURO", "commune_slug": "macul",
                "classification_document": doc["classification"],
                "has_comuna_slug": True, "comuna_slug_value": "macul",
                "has_batch_classification_state": False}

    class RaceCollection:
        def find_one(self, query):
            return db["propiedades_captacion"].find_one(query)

        def update_one(self, query, update):
            db["propiedades_captacion"].update_one({"_id": doc["_id"]},
                {"$set": {"availability_status": "DESACTIVADO"}})
            return db["propiedades_captacion"].update_one(query, update)

    with (
        patch.object(captacion_distribution, "_agent_is_active", return_value=True),
        patch.object(captacion_distribution, "_agent_open_workload", return_value=0),
        patch.object(captacion_distribution, "has_management_evidence", return_value=(False, None)),
        patch.object(captacion_distribution, "phone_learning_global_lookup_enabled", return_value=False),
        patch.object(captacion_distribution, "resolve_broker_identity", return_value=None),
        patch.object(captacion_distribution, "can_assign_property", return_value={"assignment_ready": True}),
        patch.object(captacion_distribution, "has_broker_identity", return_value=False),
    ):
        status = captacion_distribution.assign_captacion_candidate_atomically(
            db, RaceCollection(), db["captacion_management_events"], doc,
            {"id": str(executive["_id"]), "name": "Executive", "comunas_interes_norm": ["macul"]},
            candidate_scope={"portal": "yapo", "listing_ids": {"31"}, "batch_ids": {"batch-a"},
                "classification_states": {"DUEÑO_SEGURO"}, "communes": {"macul"},
                "batch_marker_fields": ["batch_id"], "availability_max_age_hours": 24,
                "expected_by_listing_id": {"31": snapshot}, "require_batch_scope": True},
        )
    stored = db["propiedades_captacion"].find_one({"listing_id": "31"})
    assert status == "race_condition"
    assert stored["availability_status"] == "DESACTIVADO"
    assert stored["gestion"].get("ejecutivo_id") is None


def test_final_yapo_guard_accepts_verified_listing_from_incomplete_batch():
    db = mongomock.MongoClient()["dynamic_distribution"]
    executive = {"_id": ObjectId(), "rol": "agente", "is_active": True}
    db["usuarios"].insert_one(executive)
    doc = _candidate("32")
    doc.update({"operational_batch_incomplete": True, "yapo_operational_item_verified": True})
    db["propiedades_captacion"].insert_one(doc)
    stored_doc = db["propiedades_captacion"].find_one({"listing_id": "32"})
    snapshot = {"availability_checked_at": stored_doc["availability_checked_at"],
                "classification_state": "DUEÑO_SEGURO", "commune_slug": "macul",
                "classification_document": stored_doc["classification"],
                "has_comuna_slug": True, "comuna_slug_value": "macul",
                "has_batch_classification_state": False}

    with (
        patch.object(captacion_distribution, "_agent_is_active", return_value=True),
        patch.object(captacion_distribution, "_agent_open_workload", return_value=0),
        patch.object(captacion_distribution, "has_management_evidence", return_value=(False, None)),
        patch.object(captacion_distribution, "phone_learning_global_lookup_enabled", return_value=False),
        patch.object(captacion_distribution, "resolve_broker_identity", return_value=None),
        patch.object(captacion_distribution, "can_assign_property", return_value={"assignment_ready": True}),
        patch.object(captacion_distribution, "has_broker_identity", return_value=False),
    ):
        status = captacion_distribution.assign_captacion_candidate_atomically(
            db, db["propiedades_captacion"], db["captacion_management_events"], doc,
            {"id": str(executive["_id"]), "name": "Executive", "comunas_interes_norm": ["macul"]},
            candidate_scope={"portal": "yapo", "listing_ids": {"32"}, "batch_ids": {"batch-a"},
                "classification_states": {"DUEÑO_SEGURO"}, "communes": {"macul"},
                "batch_marker_fields": ["batch_id"], "availability_max_age_hours": 24,
                "expected_by_listing_id": {"32": snapshot}, "require_batch_scope": True},
        )

    stored = db["propiedades_captacion"].find_one({"listing_id": "32"})
    assert status == "assigned"
    assert stored["gestion"]["ejecutivo_id"] == str(executive["_id"])
