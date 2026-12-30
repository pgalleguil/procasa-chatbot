"""Synthetic regressions: message intent versus conversation state; never send."""
import pytest
from chatbot.captacion_reply_classification import conversation_details, reply_details, classify_thread

@pytest.mark.parametrize("messages,primary,detail,latest,review",[
 (["Gracias por preguntar","Ya se vendió"],"UNAVAILABLE","SOLD","NO_SIGNAL",False),
 (["Ya fue vendido"],"UNAVAILABLE","SOLD","UNAVAILABLE",False),
 (["Por el momento estamos vendiendo sin corredor, lo tendré presente"],"NOT_INTERESTED","SELF_SELLING_NOW","NOT_INTERESTED",False),
 (["La dueña es otra persona"],"REVIEW","THIRD_PARTY_CONTACT","REVIEW",True),
 (["El aviso es muy antiguo, no tengo nada ahí"],"WRONG_CONTACT","STALE_LISTING_CONTACT","WRONG_CONTACT",True),
 (["Me interesa","No me escriban más"],"OPT_OUT","OPT_OUT","INITIAL_INTEREST",False),
 (["Gracias","Me interesa"],"INITIAL_INTEREST","INITIAL_INTEREST","NO_SIGNAL",False),
 (["No me interesa","Me interesa"],"NOT_INTERESTED","NOT_INTERESTED","NOT_INTERESTED",False),
 (["Sigue disponible","Ya se vendió"],"OWNER_AVAILABLE","AVAILABILITY_ONLY","OWNER_AVAILABLE",False),
 (["Gracias por avisar","Quizás otra propiedad","Ya se vendió"],"UNAVAILABLE","SOLD","NO_SIGNAL",True),
 (["Gracias"],"NO_SIGNAL","NO_SIGNAL","NO_SIGNAL",False),
 (["Hola"],"NO_SIGNAL","NO_SIGNAL","NO_SIGNAL",False),
 (["Sí"],"REVIEW","REVIEW","REVIEW",True),
])
def test_context(messages,primary,detail,latest,review):
    inbound=[dict(_id=str(i),content=text) for i,text in enumerate(messages)]
    r=conversation_details(inbound)
    assert (r["primary_intent"],r["primary_detail"],r["last_turn_intent"],r["requires_review"]) == (primary,detail,latest,review)
    assert r["message_count"]==len(messages)
    assert not r["followup_requested"]

def test_provenance_and_no_silent_optout_revocation():
    r=conversation_details([dict(_id="second",content="Gracias por preguntar"),dict(_id="first",content="Ya se vendió")])
    assert r["primary_message_id"]=="first" and r["last_message_id"]=="second" and r["retained_prior"]
    assert reply_details("Gracias por preguntar")["requires_review"] is False
    assert reply_details("Gracias, no me contacten más")["category"]=="OPT_OUT"
    assert classify_thread(["Gracias por preguntar","Ya se vendió"])[0]=="UNAVAILABLE"
    assert conversation_details([],opt_out=True)["primary_intent"]=="OPT_OUT"

def test_no_ownership_inference_or_callback_by_courtesy():
    assert reply_details("El dueño es otra persona")["requires_review"]
    assert not reply_details("Vendemos sin corredor por ahora")["followup_requested"]
    assert reply_details("No estamos vendiendo sin corredor")["detail"]!="SELF_SELLING_NOW"

def test_opportunity_is_not_downgraded_by_a_callback():
    result=conversation_details(["Llámame mañana","Me interesa"])
    assert result["primary_intent"]=="INITIAL_INTEREST"
    assert result["last_turn_intent"]=="CONTACT_LATER"
    assert result["followup_requested"]
    assert conversation_details(["No me escriban hasta mañana","Me interesa"])["primary_intent"]=="CONTACT_LATER"

def test_generic_interest_cannot_reopen_sold_property():
    result=conversation_details(["Me interesa","Ya se vendió"])
    assert result["primary_detail"]=="SOLD" and result["requires_review"]
    assert result["last_turn_intent"]=="INITIAL_INTEREST"

def test_explicit_broker_correction_requires_review():
    result=conversation_details(["No soy corredor","Soy corredor"])
    assert result["primary_intent"]=="REVIEW"
    assert result["primary_detail"]=="BROKER_DENIED"

def test_explicit_new_availability_supersedes_old_sold_fact():
    result=conversation_details(["Me interesa","Sigue disponible","Ya se vendió"])
    assert result["primary_intent"]=="INITIAL_INTEREST"
