import pytest
from captacion_assignment_eligibility import can_assign_property
from yapo_text_broker_veto import detect_yapo_text_broker_evidence, TEXT_BLOCK_REASON

def candidate(text,portal="yapo"):
    return {"origen":portal,"listing_id":"12345678","title":"Departamento",
    "descripcion":text,"comuna_slug":"nunoa","pipeline_complete":True,
    "pipeline_state":"CLASSIFIED","classification":{"state":"INCIERTO","pipeline_complete":True,"source":"rules","reason":"old"}}

@pytest.mark.parametrize("phrase",[
 "Comisión corredor 2% más boleta honorarios",
 "Beneficios de comprar con nosotros: mediación y seguimiento. Comisión del 2% + IVA.",
 "EJEMPLO PROPIEDADES VENDE Casa con Negocio",
 "Considerar el 2% más IVA, comisión del corredor",
 "Comisión 2% + IVA, Te acompañamos en todo el proceso",
 "Vende Marca Ejemplo Propiedades",
 "Considerar 2% de comision + iva",
 "Considerar honorarios por corretaje del 2% más IVA",
 "Precio: $ + 2% comisión corredor",
 "Contacto por whapp de corredora",
 "50% honorarios oficina corredor",
 "Somos agentes. Soy agente inmobiliario"
])
def test_incident_is_vetoed(phrase):
    d=candidate(phrase)
    assert detect_yapo_text_broker_evidence(d)
    decision=can_assign_property(d)
    assert not decision["assignment_ready"]
    assert TEXT_BLOCK_REASON in decision["assignment_block_reasons"]
    assert decision["effective_state"]=="CORREDOR_PROBABLE"

@pytest.mark.parametrize("phrase",[
 "Vende su dueño, sin corredores ni comisión",
 "No contactar corredores",
 "Sin comisión 2% + IVA",
 "Construido por Inmobiliaria Ejemplo",
 "Cerca de oficinas de corretaje",
 "Precio negociable",
 "Comisión bancaria de crédito hipotecario",
 "Agende su visita",
 "Propiedad amplia, ideal familia",
])
def test_no_false_broker(phrase):
    d=candidate(phrase)
    assert detect_yapo_text_broker_evidence(d) is None
    assert TEXT_BLOCK_REASON not in can_assign_property(d)["assignment_block_reasons"]

def test_other_portal_unchanged():
    assert detect_yapo_text_broker_evidence(candidate("Comisión corredor 2%","toctoc")) is None

def test_nested_description():
    d=candidate("")
    d["details"]={"descripcion":"Comisión corredor 2% más boleta honorarios"}
    assert TEXT_BLOCK_REASON in can_assign_property(d)["assignment_block_reasons"]
