"""Pilot isolation, conversational behavior, and actual PDF generation tests."""
from datetime import datetime, timezone
from io import BytesIO
import pytest

from chatbot import visit_pilot as p
from chatbot import visit_pilot_effects as e

NOW = datetime(2026,12,2,15,tzinfo=timezone.utc)
PHONE = "+56900000000"
EMAIL = "qa@example.test"


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setenv(p.FLAG, "1")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_PHONE", PHONE)
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_EMAIL", EMAIL)
    monkeypatch.setenv("PROCASA_VISIT_PILOT_PROPERTY_CODE", "5544")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_DRIVE_FOLDER", "synthetic-private-folder")
    return p.scope()


def row(config, **kwargs):
    return {**config, "_id": PHONE, "case_id": "case-1", "state": "waiting_intent",
        "owner_outcome": "available", "values": {"phone": PHONE},
        "outstanding_fields": [], "schedule_question_pending": False, **kwargs}


def turn(r, text, i):
    patch, effect = p.reduce_turn(r, {"provider_id": str(i), "text": text}, now=NOW)
    r.update(patch)
    return effect


def test_disabled_and_incomplete_scope(monkeypatch, config):
    monkeypatch.setenv(p.FLAG, "0")
    assert p.scope() is None
    assert e.token_filter("qa_" + "a"*32)["_id"] == {"$exists": False}
    monkeypatch.setenv(p.FLAG, "1")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_PHONE", p.ADMIN_PHONE)
    assert p.scope() is None
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_PHONE", PHONE)
    monkeypatch.delenv("PROCASA_VISIT_PILOT_DRIVE_FOLDER")
    assert p.scope() is None


def test_collections_are_disjoint_and_token_scope(config):
    assert e.collection_name(code="VIS-QA-123") == "visitas_pilot"
    assert e.collection_name(token="qa_"+"a"*32) == "visitas_pilot"
    assert e.collection_name(code="VIS-2026-1234") == "visitas"
    assert e.collection_name(token="a"*32) == "visitas"
    assert e.token_filter("a"*32) == {"security.token":"a"*32,"status":{"$ne":"deleted"}}
    assert e.token_filter("qa_"+"a"*32)["phone"] == PHONE
    assert e.token_filter("qa_invalid")["_id"] == {"$exists":False}
    doc = {"pilot_test": True, "phone":PHONE, "client_data":{"email":EMAIL},
           "property_code":"5544","pilot_actor_id":p.ADMIN_ID,
           "pilot_drive_parent":config["drive_parent"]}
    assert e.document_scope(doc)
    assert not e.document_scope(dict(doc, phone="+56911111111"))
    assert not e.document_scope(dict(doc, pilot_test=False))


def test_complete_real_text_pilot_conversation(config):
    r = row(config)
    first = turn(r, "Me gustaría visitar la propiedad", 1)
    assert first["kind"] == "client_message"
    assert all(x in first["message"] for x in ("nombre completo","RUT","correo electrónico","días y horarios"))
    assert PHONE not in first["message"]
    assert turn(r, "Mi nombre completo es Cliente Prueba", 2) is None
    assert turn(r, "Mi RUT es 99.999.999-9", 3) is None
    assert turn(r, "Mi correo es qa@example.test", 4) is None
    assert turn(r, "Los sábados por la mañana", 5) == {"kind":"issue_order"}
    assert r["state"] == "order_reserved"


@pytest.mark.parametrize("phrase", ["No quiero visitar la propiedad", "Quizás quiero visitar", "Hola"])
def test_no_positive_intent_no_action(config,phrase):
    r = row(config)
    assert turn(r,phrase,1) is None
    assert r["state"] == "waiting_intent"


@pytest.mark.parametrize("outcome", ["unavailable","no_response"])
def test_owner_simulation_alternatives_only(config,outcome):
    r = row(config,owner_outcome=outcome)
    assert turn(r,"Quiero visitar la propiedad",1) == {"kind":"admin_alert","reason":outcome}
    assert r["state"] == "alternatives_required"


@pytest.mark.parametrize("phrase,state", [
    ("Ya no me interesa","cancelled"),
    ("No quiero enviar mi RUT","manual_review"),
    ("Prefiero firmar en papel","manual_review"),
    ("Mi correo es otro@example.test","manual_review"),
    ("Mi RUT es 12.345.678-5","manual_review"),
])
def test_no_document_on_refusal_or_out_of_scope_identity(config,phrase,state):
    r = row(config)
    turn(r,"Me gustaría visitar la propiedad",1)
    assert turn(r,phrase,2) is None
    assert r["state"] == state


def test_pilot_original_and_signed_pdf_have_no_commercial_obligation():
    import pypdf
    from services.pdf_generator_visitas import PDFGeneratorVisitas as PDF
    from services.security_contracts import SecurityContracts
    data = {"visita_code":"VIS-QA-SYNTHETIC", "property_code":"5544",
        "cliente_nombre":"Cliente Prueba","cliente_rut":"99999999-9",
        "property_tipo":"Departamento","ejecutivo_nombre":"Ejecutivo Prueba",
        "pilot_test":True}
    original = PDF.generate_original_contract(data)
    def extract(raw):
        return "\n".join(page.extract_text() or "" for page in pypdf.PdfReader(BytesIO(raw)).pages)
    original_text = extract(original)
    assert "PRUEBA SIN VALIDEZ COMERCIAL" in original_text
    assert "No constituye encargo" in original_text
    assert "nos comprometemos a pagar" not in original_text
    commercial = extract(PDF.generate_original_contract(dict(data,pilot_test=False)))
    assert "nos comprometemos a pagar" in commercial
    evidence = {"visita_code":"synthetic-transaction","contract_code":"VIS-QA-SYNTHETIC",
        "server_timestamp":"2026-12-02T15:00:00+00:00",
        "original_hash":SecurityContracts.hash_document(original),"timeline_hash":"b"*64}
    signed = PDF.generate_signed_contract(original,{"pilot_test":True,
        "client_data":{"nombre":"Cliente Prueba","rut":"99999999-9"}}, evidence,
        "https://example.test/verify")
    assert "ANEXO DE FIRMA" in extract(signed)
    assert "No genera obligaciones comerciales" in extract(signed)
    assert SecurityContracts.hash_document(signed) != SecurityContracts.hash_document(original)


def test_office_scope_never_preloads_client_email(monkeypatch, config):
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CHANNEL", "office")
    assert p.scope() is None  # a third party cannot use the office pilot
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_PHONE", p.ADMIN_PHONE)
    cfg = p.scope()
    assert cfg["channel"] == "office"
    r = row(cfg, _id=p.ADMIN_PHONE, values={"phone": p.ADMIN_PHONE})
    assert "email" not in r["values"]
    first = turn(r, "Me gustaría visitar la propiedad", 1)
    assert first["kind"] == "client_message"
    assert all(x in first["message"] for x in ("nombre completo", "RUT", "correo electrónico", "días y horarios"))
    assert EMAIL not in first["message"]
    assert p.ADMIN_PHONE not in first["message"]
    assert turn(r, "Mi nombre completo es Cliente Prueba", 2) is None
    assert turn(r, "Mi RUT es 99.999.999-9", 3) is None
    assert turn(r, "Los sábados por la mañana", 4) is None
    assert "email" not in r["values"]
    assert r["state"] == "collecting"
    assert turn(r, "Mi correo es qa@example.test", 5) == {"kind":"issue_order"}
