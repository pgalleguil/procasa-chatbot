"""Labeled synthetic text cases. Not production accuracy or a model holdout."""
from datetime import datetime, timezone
import pytest
from chatbot.visit_automation_evidence import owner_reply, client_reply

NOW = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)

OWNER = [
 ("Sí, sigue disponible", "available"), ("Si, sigue disponible", "available"),
 ("Sí, está disponible.", "available"), ("Sigue disponible", "available"),
 ("La propiedad sigue disponible", "available"), ("Disponible para arriendo", "available"),
 ("Está disponible para la venta", "available"), ("Continúa disponible, gracias", "available"),
 ("Hola, la casa está disponible", "available"), ("Buenas, disponible", "available"),
 ("Ya la vendí", "unavailable"), ("Ya lo arrendé", "unavailable"),
 ("Se vendió", "unavailable"), ("Se arrendó", "unavailable"),
 ("Ya no está disponible", "unavailable"), ("No sigue disponible", "unavailable"),
 ("La propiedad está arrendada", "unavailable"), ("Está vendido", "unavailable"),
 ("Está reservada", "reserved_property"), ("Lo tengo reservado", "reserved_property"),
 ("Está en reserva", "reserved_property"), ("Por ahora no recibo visitas", "suspended"),
 ("No autorizo visitas", "suspended"), ("No recibimos visitas por ahora", "suspended"),
 ("Cambié el precio", "price_changed"), ("Subió el precio", "price_changed"),
 ("Sí", "review"), ("Ya", "review"), ("Ok", "review"), ("👍", "review"),
 ("", "review"), ("Si sigue disponible", "review"),
 ("Si está disponible", "review"), ("Sí, pero ya la reservé", "review"),
 ("Sí, aunque no quiero visitas", "review"), ("Sí, la otra", "review"),
 ("¿Sigue disponible?", "review"), ("Sí, ¿cuál propiedad?", "review"),
 ("Creo que sigue disponible", "review"), ("Quizás está disponible", "review"),
 ("No sé si sigue disponible", "review"), ("Depende", "review"),
 ("La otra casa sigue disponible", "review"), ("Sí, excepto los fines de semana", "review"),
 ("Sí, pero cambió el precio", "review"), ("Mañana te aviso", "review"),
 ("Si queda disponible le aviso", "review"), ("Lo estoy pensando", "review"),
 ("Sigue disponivle", "review"), ("Te mando un audio", "review"),
]
@pytest.mark.parametrize("phrase,expected", OWNER)
def test_owner_text(phrase,expected):
    operation = "Venta" if "venta" in phrase else "Arriendo"
    assert owner_reply(phrase,correlated=True,unique_open_request=True,operation=operation)==expected

@pytest.mark.parametrize("phrase", ["Sí, sigue disponible","Ya la vendí","Está reservada"])
@pytest.mark.parametrize("correlated,unique", [(False,True),(True,False),(False,False)])
def test_owner_scope_required(phrase,correlated,unique):
    assert owner_reply(phrase,correlated=correlated,unique_open_request=unique)=="review"


def parse(text,**kw):
    args=dict(evidence_id="customer-1", search_id="search", now=NOW,
              authenticated=True, requested_fields=("rut","email","nombre"),
              schedule_requested=True)
    args.update(kw)
    return client_reply(text,**args)


@pytest.mark.parametrize("phrase,flag,value", [
 ("No me escriban más","contact_allowed",False),
 ("Por favor no me contacten","contact_allowed",False),
 ("STOP","contact_allowed",False),
 ("Denme de baja","contact_allowed",False),
 ("No quiero más mensajes","contact_allowed",False),
 ("Ya no me interesa","status","cancelled"),
 ("Ya no quiero visitar","status","cancelled"),
 ("Me arrepentí","status","cancelled"),
 ("Cancelemos la visita","status","cancelled"),
 ("No quiero seguir con la visita","status","cancelled"),
 ("Prefiero firmar en papel","signature_mode","physical"),
 ("Prefiero una orden física","signature_mode","physical"),
 ("Prefiero firmar presencialmente","signature_mode","physical"),
 ("No abro enlaces","signature_mode","declined"),
 ("No abro links","signature_mode","declined"),
 ("No quiero firmar digitalmente","signature_mode","declined"),
 ("No confío en el enlace","signature_mode","declined"),
 ("No quiero enviar mi RUT","data_collection_declined",True),
 ("No voy a compartir mis datos".replace("mis datos","datos"),"data_collection_declined",True),
 ("¿Para qué necesitan mi RUT?","data_collection_declined",True),
 ("¿Por qué me piden mi RUT?","data_collection_declined",True),
 ("No doy mi RUT","data_collection_declined",True),
 ("Ya estoy coordinando con el ejecutivo","human_takeover",True),
 ("Ya hablé con la ejecutiva","human_takeover",True),
])
def test_client_stop_signals(phrase,flag,value):
    r=parse(phrase)
    assert r["flags"].get(flag)==value
    assert not r["values"] and not r["preference"]


@pytest.mark.parametrize("phrase,expected", [
 ("Mi RUT es 12.345.678-5",{"rut":"12.345.678-5"}),
 ("12345678-5",{"rut":"12345678-5"}),
 ("123456785",{"rut":"12345678-5"}),
 ("Mi RUT es 123456785",{"rut":"12345678-5"}),
 ("123456780",{}),
 ("Mi teléfono es 123456785",{}),
 ("Mi correo es carolina@example.test",{"email":"carolina@example.test"}),
 ("carolina@example.test",{"email":"carolina@example.test"}),
 ("Mi nombre completo es Carolina Pérez",{"nombre":"Carolina Pérez"}),
 ("Me llamo José Muñoz",{"nombre":"José Muñoz"}),
 ("Nombre completo: Ana María Soto",{"nombre":"Ana María Soto"}),
 ("Mi RUT es 12.345.678-5; mi correo es carolina@example.test",{"rut":"12.345.678-5","email":"carolina@example.test"}),
 ("Mi nombre es Ana Soto; correo ana@example.test",{"nombre":"Ana Soto","email":"ana@example.test"}),
 ("Mi RUT es 12.345.678-0",{}),
 ("Mi RUT es 00.000.000-0",{}),
 ("El RUT de mi esposo es 12.345.678-5",{}),
 ("El correo de mi pareja es pareja@example.test",{}),
 ("Por ejemplo 12.345.678-5",{}),
 ("Mi RUT es 12.345.678-5 o 11.111.111-1",{}),
 ("Mi correo es a@example.test o b@example.test",{}),
 ("Mi nombre es Sin Nombre",{}),
 ("Muchas gracias",{}), ("Buenos días",{}),
 ("Hola",{}), ("1234",{}), ("+56912345678",{}),
 ("El código es 1234",{}), ("No es mi RUT 12.345.678-5",{}),
 ("Me dieron el correo de otra persona: otra@example.test",{}),
])
def test_client_data(phrase,expected):
    assert parse(phrase)["values"]==expected

@pytest.mark.parametrize("phrase,kind", [
 ("Los sábados por la mañana","recurring"),
 ("Todos los lunes en la tarde","recurring"),
 ("Cada miércoles AM","recurring"),
 ("Los viernes PM","recurring"),
 ("Los lunes y martes por la mañana","recurring"),
 ("Cualquier día y horario","flexible"),
 ("Cuando pueda el propietario","flexible"),
 ("Tengo disponibilidad completa","flexible"),
 ("Cualquier horario",None), ("Este sábado en la mañana",None),
 ("Mañana a las 10",None), ("Hoy en la tarde",None),
 ("No puedo los sábados por la mañana",None),
 ("Los lunes por la mañana excepto feriados",None),
 ("Los lunes AM y viernes PM",None),
 ("Quizás los viernes PM",None), ("El sábado",None),
 ("Por la mañana",None), ("Ok",None), ("👍",None),
])
def test_schedule(phrase,kind):
    pref=parse(phrase)["preference"]
    assert (pref or {}).get("kind")==kind

@pytest.mark.parametrize("phrase", ["Mi RUT es 12.345.678-5","Los sábados por la mañana","STOP"])
def test_unauthenticated_evidence(phrase):
    r=parse(phrase,authenticated=False)
    assert r["review"] and not r["flags"] and not r["values"] and not r["preference"]

def test_preference_correction_invalidates_previous():
    assert parse("Ya no puedo los sábados por la mañana")["preference_invalidated"]


@pytest.mark.parametrize("phrase", ["No la vendí","No lo arrendé","No está arrendada","Disponible para arriendo"])
def test_owner_conflicting_or_negated_evidence(phrase):
    assert owner_reply(phrase,correlated=True,unique_open_request=True,operation="Venta")=="review"


@pytest.mark.parametrize("text,status,action", [
    ("Sí", "available", "RECORD_VERIFIED_RESPONSE"),
    ("No", "unavailable", "RECORD_VERIFIED_RESPONSE"),
    ("Pueden mostrarlo", "available", "RECORD_VERIFIED_RESPONSE"),
    ("Gracias", "review", "WAIT_OWNER"),
    ("Estoy fuera de Santiago", "review", "WAIT_OWNER"),
    ("¿Cuándo me depositan?", "review", "WAIT_OWNER"),
    ("Disponible desde enero", "review", "WAIT_OWNER"),
    ("Llámame", "review", "ALERT_EXECUTIVE"),
    ("¿De qué propiedad me habla?", "review", "CLARIFY_PROPERTY_ONCE"),
    ("No me escriban más", "review", "SUPPRESS_OWNER_CONTACT"),
    ("Sí, pero cambió el precio", "price_changed", "MANUAL_REVIEW"),
    ("Sí, pero ya la arrendé", "review", "WAIT_OWNER"),
])
def test_current_single_question_owner_routing(text, status, action):
    from chatbot.visit_automation_evidence import owner_reply_action
    assert owner_reply_action(text, correlated=True, unique_open_request=True,
        operation="Arriendo", single_question=True) == {"status": status, "action": action}


def test_unrelated_or_ambiguous_owner_reply_never_confirms_or_clarifies_twice():
    from chatbot.visit_automation_evidence import owner_reply_action
    args = {"operation": "Arriendo", "single_question": True}
    assert owner_reply_action("Sí", correlated=False, unique_open_request=True, **args)["action"] == "MANUAL_REVIEW"
    assert owner_reply_action("Sí", correlated=True, unique_open_request=False, **args)["action"] == "MANUAL_REVIEW"
    assert owner_reply_action("¿De qué propiedad me habla?", correlated=True, unique_open_request=True,
                              clarification_sent=True, **args)["action"] == "MANUAL_REVIEW"
    assert owner_reply_action("Sí", correlated=True, unique_open_request=True,
                              operation="Arriendo")["action"] == "WAIT_OWNER"


def test_compact_rut_requires_request_or_explicit_identity():
    assert parse("123456785", requested_fields=())["values"] == {}
