"""Cross-filter regression: catalogs follow the full query and RBAC."""
import mongomock
from bson import ObjectId

from api_captacion import _captacion_filter_catalogs
from captacion_visibility import captacion_new_extraction_query


def test_facets_exclude_only_their_own_filter_and_keep_scope():
    db = mongomock.MongoClient().db
    coll = db.properties
    version = captacion_new_extraction_query()["yapo_batch_classification.classifier_version"]["$in"][0]
    def doc(portal, commune, state, op, kind, owner, new=False):
        return {"origen": portal, "comuna": commune, "operacion": op, "tipo_propiedad": kind,
                "classification": {"state": "INCIERTO"},
                "gestion": {"estado": state, "ejecutivo_asignado": owner},
                "yapo_batch_classification": {"classifier_version": version if new else "legacy"}}
    coll.insert_many([
        doc("yapo", "Maipú", "NUEVO", "venta", "casas", "Mariela", True),
        doc("yapo", "Ñuñoa", "NUEVO", "arriendo", "departamento", "Mariela", True),
        doc("toctoc", "Vitacura", "Captado", "venta", "casa", "Mariela"),
        doc("yapo", "Talca", "Sin respuesta", "venta", "casa", "Hernán", True),
    ])
    extraction = captacion_new_extraction_query()
    executive = {"gestion.ejecutivo_asignado": "Mariela"}
    query = {"$and": [{"classification.state": {"$in": ["INCIERTO"]}}, executive, extraction]}
    facets = {"executive": executive, "extraction": extraction}
    result = _captacion_filter_catalogs(coll, db, query, facets, include_all=True, include_executives=True)
    assert [row["value"] for row in result["portals"]] == ["yapo"]
    assert result["communes"] == ["Maipú", "Ñuñoa"]
    assert result["operations"] == ["arriendo", "venta"]
    assert {row["value"] for row in result["property_types"]} == {"casa", "departamento"}
    assert [row["value"] for row in result["statuses"]] == ["NUEVO"]
    assert result["executives"] == ["Hernán", "Mariela"]
    assert result["extractions"] == ["nueva", "anterior"]

    # An agent's assignment clause is not an optional facet.
    agent_result = _captacion_filter_catalogs(coll, db, query, {"extraction": extraction},
                                              include_all=True, include_executives=False)
    assert agent_result["communes"] == ["Maipú", "Ñuñoa"]
    assert "executives" not in agent_result
    invalid = {"origen": "toctoc"}
    empty = _captacion_filter_catalogs(coll, db, {"$and": [executive, extraction, invalid]},
                                      {"extraction": extraction, "portal": invalid}, include_all=True)
    assert empty["communes"] == []
    assert empty["statuses"] == []
    assert empty["operations"] == []
    assert [row["value"] for row in empty["portals"]] == ["yapo"]
    assert empty["extractions"] == ["anterior"]
