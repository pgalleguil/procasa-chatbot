import pytest
from datetime import datetime,timedelta,timezone
from chatbot.captacion_reply_classification import reply_details,conversation_details

@pytest.mark.parametrize("text,category,detail,level",[
    ("Por ahora prefiero vender sin corredor","NOT_INTERESTED","SELF_SELLING_NOW",0),
    ("Prefiero vender por mi cuenta","NOT_INTERESTED","SELF_SELLING_NOW",0),
    ("Ese aviso es antiguo","REVIEW","STALE_LISTING",0),
    ("El anuncio es antiguo","REVIEW","STALE_LISTING",0),
    ("Escríbeme el 15 de enero","CONTACT_LATER","CALLBACK_DATE",0),
    ("Me interesa","INITIAL_INTEREST","INITIAL_INTEREST",3),
    ("Me interesa conocer más","INITIAL_INTEREST","INITIAL_INTEREST",3),
    ("Quiero que ustedes vendan mi casa, llámame mañana","OPPORTUNITY","QUALIFIED_CALLBACK",5),
    ("¿Me pueden mandar una propuesta para venderla?","OPPORTUNITY","PROPOSAL_REQUESTED",4),
    ("Soy la dueña y quiero trabajar con ustedes","OPPORTUNITY","QUALIFIED_INTEREST",4),
    ("Soy dueño, mándenme una propuesta","OPPORTUNITY","PROPOSAL_REQUESTED",4),
    ("¿La valorización tiene algún costo?","INFO","VALUATION_QUERY",2),
    ("Solo quiero saber cuánto vale mi casa","INFO","VALUATION_QUERY",2),
    ("Si tienen comprador podemos conversar","INITIAL_INTEREST","CONDITIONAL_INTEREST",3),
    ("No quiero firmar exclusividad","INFO","COMMERCIAL_OBJECTION",2),
    ("Tengo corredora, pero no estoy conforme","REPRESENTED","REPRESENTED_POSSIBLE_OPENNESS",0),
    ("No quiero contratar, mándenme una propuesta","REVIEW","REVIEW",0),
    ("Soy corredor, podemos hacer canje","BROKER","BROKER_CANJE",0),
    ("Gracias, no me escriban nuevamente","OPT_OUT","OPT_OUT",0),
])
def test_commercial_levels(text,category,detail,level):
    r=reply_details(text)
    assert (r["category"],r["detail"],r["commercial_level"])==(category,detail,level)
    assert r["opportunity_qualified"]==(level>=4)

def test_context_and_separate_status():
    r=conversation_details(["Mañana a las seis","Me interesa"])
    assert r["primary_intent"]=="INITIAL_INTEREST" and r["commercial_level"]==3
    assert r["primary_detail"]=="INTEREST_SCHEDULE_PREFERENCE"
    assert not r["opportunity_qualified"] and not r["followup_requested"]
    r=conversation_details(["Gracias","Soy la dueña y quiero trabajar con ustedes"])
    assert r["opportunity_qualified"] and r["stated_role"]=="OWNER_DECLARED"
    r=conversation_details(["Quiero trabajar con ustedes","Soy corredor"])
    assert not r["opportunity_qualified"] and r["requires_review"]
    r=conversation_details(["Me interesa","Ya se vendió"])
    assert not r["opportunity_qualified"] and r["availability"]=="SOLD"
    r=conversation_details(["Quiero trabajar con ustedes","No me contacten más"])
    assert r["primary_intent"]=="OPT_OUT" and not r["opportunity_qualified"]
    r=conversation_details(["Se vendió, pero tengo otro departamento"])
    assert r["availability"]=="SOLD" and not r["opportunity_qualified"]

def test_outgoing_context_requires_strict_order_and_unambiguous_question():
    stamp=datetime(2026,12,30,13,tzinfo=timezone.utc)
    reply={"_id":"in","timestamp":stamp,"content":"Sí"}
    def ctx(text,delta=timedelta(seconds=1)):
        return conversation_details([reply],outbound=[{"timestamp":stamp-delta,"content":text}])
    assert ctx("¿Te gustaría conocer cómo trabajamos?")["primary_intent"]=="INITIAL_INTEREST"
    assert ctx("¿Sigue disponible?")["availability"]=="AVAILABLE"
    assert not ctx("¿Te gustaría conocer cómo trabajamos?")["opportunity_qualified"]
    assert ctx("¿Te envío una propuesta para vender tu casa?")["opportunity_qualified"]
    assert ctx("¿Sigue disponible? ¿Te gustaría conocer cómo trabajamos?")["primary_intent"]=="REVIEW"
    assert ctx("¿Te gustaría conocer cómo trabajamos?",timedelta(0))["primary_intent"]=="REVIEW"
    assert ctx("¿Te gustaría conocer cómo trabajamos?",-timedelta(seconds=1))["primary_intent"]=="REVIEW"
    assert conversation_details([reply])["primary_intent"]=="REVIEW"
