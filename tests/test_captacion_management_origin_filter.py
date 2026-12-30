from datetime import datetime, timezone
from pathlib import Path

import mongomock
from api_captacion import captacion_management_origin_query, captacion_management_origin_label


def test_origin_filter_matches_badge_and_never_infers_from_state():
    db=mongomock.MongoClient().test
    now=datetime(2026,12,30,tzinfo=timezone.utc)
    docs=[
      {"_id":"central","gestion":{"assignment_cycle_id":"c","estado":"En gestión",
        "contacto_centralizado_at":now,"contacto_centralizado_cycle_id":"c"}},
      {"_id":"exec","gestion":{"assignment_cycle_id":"c","first_valid_action_at":now}},
      {"_id":"both","gestion":{"assignment_cycle_id":"c","first_valid_action_at":now,
        "contacto_centralizado_at":now,"contacto_centralizado_cycle_id":"c"}},
      {"_id":"manual_wa","gestion":{"assignment_cycle_id":"c","primer_whatsapp_cycle_id":"c",
        "primer_whatsapp_origen":"EXECUTIVE","primer_whatsapp_at":now}},
      {"_id":"central_first","gestion":{"assignment_cycle_id":"c","primer_whatsapp_cycle_id":"c",
        "primer_whatsapp_origen":"CENTRAL_AUTOMATED","primer_whatsapp_at":now}},
      {"_id":"stale","gestion":{"assignment_cycle_id":"new","contacto_centralizado_cycle_id":"old",
        "contacto_centralizado_at":now,"primer_whatsapp_origen":"EXECUTIVE","primer_whatsapp_at":now,"primer_whatsapp_cycle_id":"old"}},
      {"_id":"legacy","gestion":{"estado":"En gestión","intent_count":3}},
      {"_id":"empty","gestion":{}},
      {"_id":"uncycled","gestion":{"primer_whatsapp_origen":"EXECUTIVE","primer_whatsapp_at":now,"first_valid_action_at":now}},
    ]
    db.properties.insert_many(docs)
    expected={"centralizada":{"central","central_first"},"ejecutivo":{"exec","manual_wa"},"ambas":{"both"},
              "sin_origen":{"stale","legacy","empty","uncycled"}}
    for value, ids in expected.items():
        assert {row["_id"] for row in db.properties.find(captacion_management_origin_query(value))}==ids
        assert {row["_id"] for row in docs if captacion_management_origin_label(row)==value}==ids
    assert captacion_management_origin_query("") is None


def test_filter_does_not_replace_rbac_clause():
    db=mongomock.MongoClient().test
    dt=datetime(2026,12,30,tzinfo=timezone.utc)
    for uid in ("agent-a","agent-b"):
        db.properties.insert_one({"gestion":{"ejecutivo_id":uid,"assignment_cycle_id":"c",
            "contacto_centralizado_at":dt,"contacto_centralizado_cycle_id":"c"}})
    q={"$and":[{"gestion.ejecutivo_id":"agent-a"},captacion_management_origin_query("centralizada")]}
    assert db.properties.count_documents(q)==1


def test_list_filter_wired_through_pagination_and_visual():
    root=Path(__file__).resolve().parents[1]
    route=(root/"webhook.py").read_text(encoding="utf8")
    template=(root/"templates/captacion_list.html").read_text(encoding="utf8")
    assert "management_origin_filter=current_management_origin" in route
    assert '"origen_gestion": current_management_origin' in route
    assert 'name="origen_gestion"' in template
    assert 'data-filter-param="origen_gestion"' in template
    assert 'item.management_origin in [\'centralizada\',\'ambas\']' in template
    assert 'item.management_origin in [\'ejecutivo\',\'ambas\']' in template


def test_management_origin_tags_are_grouped_below_status():
    from jinja2 import Environment
    import re
    root=Path(__file__).resolve().parents[1]
    template=(root/"templates/captacion_list.html").read_text(encoding="utf8")
    cell=re.search(r'<td class="text-center" data-label="Gestión">(.*?)</td>',template,re.S).group(1)
    for origin,count in (("centralizada",1),("ejecutivo",1),("ambas",2),("sin_origen",0)):
        html=Environment().from_string(cell).render(item={"estado":"EN GESTIÓN","management_origin":origin},current_management_origin="")
        assert html.count('class="management-origin-tag ')==count
        if count:
            assert html.index('badge-custom') < html.index('class="management-origin-row"') < html.index('class="management-origin-tag ')
        else:
            assert 'class="management-origin-row"' not in html
    assert re.search(r'\.management-origin-row\s*\{[^}]*display:\s*flex;[^}]*justify-content:\s*center;',template,re.S)
