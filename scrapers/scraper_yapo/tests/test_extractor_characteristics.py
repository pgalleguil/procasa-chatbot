from scrapers.scraper_yapo.enrich import reconcile_surfaces
from scrapers.scraper_yapo.extractor import extract_listing_fields


def _current_yapo_detail(**overrides):
    values = {
        "title": "Departamento de 2 dormitorios y 1 baño",
        "features": """
          <div class="flex flex-wrap gap-x-4 gap-y-2 md:gap-x-8">
            <div class="flex flex-col items-start gap-0"><span>Dormitorios</span><span>2</span></div>
            <div class="flex flex-col items-start gap-0"><span>Baños</span><span>1</span></div>
            <div class="flex flex-col items-start gap-0"><span>Área construida</span><span>88 m²</span></div>
            <div class="flex flex-col items-start gap-0"><span>Estacionamiento</span><span>1</span></div>
          </div>
          <div class="flex items-stretch gap-3 p-1.5"><div class="flex-1 min-w-0"><p class="text-xs text-muted-foreground whitespace-nowrap">Área total</p><p class="text-sm font-medium">120 m²</p></div></div>
        """,
        "description": "<section><h2>Descripción</h2><p>Superficie útil: 80 m².</p></section>",
        "actions": '<div class="ActionLeadButtons"><button>Llamar</button><button>Enviar mensaje</button></div>',
    }
    values.update(overrides)
    return f"""<!doctype html><html><head><link rel="canonical" href="https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/depto/32281940"></head>
    <body><main><section><div class="space-y-4 flex-1"><h1>{values['title']}</h1>{values['features']}</div>
    {values['description']}{values['actions']}</section></main></body></html>"""


def test_current_yapo_feature_tiles_map_rooms_and_separate_areas():
    parsed = extract_listing_fields(_current_yapo_detail(), "https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/depto/32281940")
    parsed = reconcile_surfaces(parsed)

    assert parsed["dormitorios"] == 2
    assert parsed["banos"] == 1
    assert parsed["estacionamientos"] == 1
    assert parsed["m2_construidos"] == 88
    assert parsed["m2_totales"] == 120
    assert parsed["superficie_util"] == 80
    assert parsed["superficie_total"] == 120
    assert parsed["property_characteristics_evidence"]["dormitorios"]["candidates"][0]["source"] == "yapo_detail_feature"


def test_title_and_description_fallback_requires_explicit_room_labels():
    html = _current_yapo_detail(
        features="",
        title="Departamento en Santiago",
        description="<section><h2>Descripción</h2><p>Cuenta con 3 dormitorios y 2 baños.</p></section>",
    )
    parsed = extract_listing_fields(html, "https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/depto/32281940")

    assert parsed["dormitorios"] == 3
    assert parsed["banos"] == 2
    assert parsed["property_characteristics_evidence"]["dormitorios"]["candidates"]


def test_portal_contact_button_is_not_usable_contact_data():
    parsed = extract_listing_fields(_current_yapo_detail(), "https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/depto/32281940")
    assert parsed["contact_button_available"] is True
    assert parsed["contact_data_available"] is False
    assert parsed["contact_available"] is False
    assert parsed["contact_status"] == "CONTACT_BUTTON_ONLY"


def test_explicit_contact_data_is_separate_from_button_presence():
    html = _current_yapo_detail(actions="<div class=\"ActionLeadButtons\"><button>Enviar mensaje</button><a href=\"tel:+56912345678\">+56 9 1234 5678</a></div>")
    parsed = extract_listing_fields(html, "https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/depto/32281940")

    assert parsed["contact_button_available"] is True
    assert parsed["contact_phone"] == "+56912345678"
    assert parsed["contact_data_available"] is True
    assert parsed["contact_status"] == "CONTACT_DATA_AVAILABLE"
