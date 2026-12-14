from pathlib import Path

from jinja2 import Environment

from api_captacion import build_yapo_classification_indicator


ROOT = Path(__file__).resolve().parents[1]


def test_all_yapo_states_map_to_the_required_indicators():
    expected = {
        "DUEÑO_SEGURO": ("Dueño seguro", "yapo-classification-indicator--owner-safe"),
        "DUEÑO_PROBABLE": ("Dueño probable", "yapo-classification-indicator--owner-probable"),
        "INCIERTO": ("Anunciante incierto", "yapo-classification-indicator--uncertain"),
        "CORREDOR_PROBABLE": ("Corredor probable", "yapo-classification-indicator--broker-probable"),
        "CORREDOR_SEGURO": ("Corredor seguro", "yapo-classification-indicator--broker-safe"),
    }

    for state, (label, css_class) in expected.items():
        indicator = build_yapo_classification_indicator({
            "origen": "yapo",
            "classification": {"final_state": state},
        })
        assert indicator["visible"] is True
        assert indicator["state"] == state
        assert indicator["label"] == label
        assert indicator["css_class"] == css_class
        assert "probability" not in indicator


def test_effective_classification_wins_and_batch_difference_is_explained():
    indicator = build_yapo_classification_indicator({
        "origen": "YAPO",
        "classification": {"final_state": "DUEÑO_PROBABLE"},
        "yapo_batch_classification": {"state": "INCIERTO"},
    })

    assert indicator["state"] == "DUEÑO_PROBABLE"
    assert indicator["effective_state"] == "DUEÑO_PROBABLE"
    assert indicator["batch_state"] == "INCIERTO"
    assert indicator["conflict"] is True
    assert "se muestra la clasificación efectiva" in indicator["title"]
    assert indicator["comparison_label"] == "Lote YAPO: INCIERTO"


def test_effective_state_has_priority_over_final_state_and_is_compared_to_batch():
    matching = build_yapo_classification_indicator({
        "origen": "yapo",
        "classification": {
            "effective_state": "OWNER_PROBABLE",
            "final_state": "OWNER_CONFIRMED",
        },
        "yapo_batch_classification": {"state": "DUEÑO_PROBABLE"},
    })
    assert matching["state"] == "DUEÑO_PROBABLE"
    assert matching["effective_state"] == "DUEÑO_PROBABLE"
    assert matching["batch_state"] == "DUEÑO_PROBABLE"
    assert matching["conflict"] is False
    assert "coincide con yapo_batch_classification" in matching["title"]

    conflict = build_yapo_classification_indicator({
        "origen": "yapo",
        "classification": {
            "effective_state": "BROKER_PROBABLE",
            "final_state": "OWNER_CONFIRMED",
        },
        "yapo_batch_classification": {"state": "BROKER_CONFIRMED"},
    })
    assert conflict["state"] == "CORREDOR_PROBABLE"
    assert conflict["batch_state"] == "CORREDOR_SEGURO"
    assert conflict["conflict"] is True
    assert conflict["comparison_label"] == "Lote YAPO: CORREDOR_SEGURO"


def test_supported_effective_fields_and_canonical_aliases_are_displayed():
    cases = (
        ({"classification": {"final": "BROKER_CONFIRMED"}}, "CORREDOR_SEGURO"),
        ({"classification": {"canonical_final": "OWNER_PROBABLE"}}, "DUEÑO_PROBABLE"),
        ({"classification_state": "uncertain"}, "INCIERTO"),
        ({"details": {"classification_state": "CORREDOR-PROBABLE"}}, "CORREDOR_PROBABLE"),
    )
    for fields, expected_state in cases:
        indicator = build_yapo_classification_indicator({"source_portal": "yapo.cl", **fields})
        assert indicator["state"] == expected_state


def test_batch_classification_is_a_display_fallback_only():
    indicator = build_yapo_classification_indicator({
        "origen": "yapo",
        "yapo_batch_classification": {"state": "INCIERTO"},
    })

    assert indicator["state"] == "INCIERTO"
    assert indicator["effective_state"] == ""
    assert indicator["comparison_label"] == "Fuente: clasificación del lote YAPO"
    assert "classification" not in indicator


def test_other_portals_do_not_receive_a_yapo_indicator():
    indicator = build_yapo_classification_indicator({
        "origen": "toctoc",
        "classification": {"final_state": "DUEÑO_SEGURO"},
    })

    assert indicator["visible"] is False
    assert indicator["css_class"] == ""


def test_list_and_detail_templates_use_the_shared_indicator_without_cohort_gate():
    list_source = (ROOT / "templates" / "captacion_list.html").read_text(encoding="utf-8")
    detail_source = (ROOT / "templates" / "captacion_detail.html").read_text(encoding="utf-8")

    Environment().from_string(list_source)
    Environment().from_string(detail_source)

    list_gate = "if item.yapo_classification_indicator.visible"
    cohort_gate = "if item.is_new_yapo_cohort"
    indicator_position = list_source.index(list_gate)
    column_start = list_source.index('data-label="Anunciante / indicador"')
    column_end = list_source.index("</td>", column_start)
    assert column_start < indicator_position < column_end
    assert indicator_position < list_source.index(cohort_gate, column_start, column_end)
    assert "if prop.yapo_classification_indicator.visible" in detail_source
    assert "/static/css/yapo-classification-indicator.css" in list_source
    assert "/static/css/yapo-classification-indicator.css" in detail_source


def test_list_indicator_renders_for_yapo_outside_the_historical_cohort():
    list_source = (ROOT / "templates" / "captacion_list.html").read_text(encoding="utf-8")
    start = list_source.index('<td class="text-center" data-label="Anunciante / indicador"')
    end = list_source.index("</td>", start) + len("</td>")
    template = Environment().from_string(list_source[start:end])
    indicator = {
        "visible": True,
        "css_class": "yapo-classification-indicator--uncertain",
        "label": "Anunciante incierto",
        "title": "Clasificación efectiva: INCIERTO.",
        "comparison_label": "",
    }
    rendered = template.render(item={
        "yapo_classification_indicator": indicator,
        "is_new_yapo_cohort": False,
        "owner_probability_sort": -1,
        "owner_probability_title": "Sin probabilidad numérica",
        "owner_probability_display": "S/I",
    })

    assert "Anunciante incierto" in rendered
    assert "yapo-classification-indicator--uncertain" in rendered
    assert "S/I" not in rendered


def test_list_hides_missing_yapo_probability_but_keeps_a_valid_zero_value():
    list_source = (ROOT / "templates" / "captacion_list.html").read_text(encoding="utf-8")
    start = list_source.index('<td class="text-center" data-label="Anunciante / indicador"')
    end = list_source.index("</td>", start) + len("</td>")
    template = Environment().from_string(list_source[start:end])
    indicator = {
        "visible": True,
        "css_class": "yapo-classification-indicator--uncertain",
        "label": "Anunciante incierto",
        "title": "Clasificación efectiva: INCIERTO.",
        "comparison_label": "",
    }

    for cohort, display in ((False, "S/I"), (True, "Probabilidad no calculada")):
        rendered = template.render(item={
            "yapo_classification_indicator": indicator,
            "is_new_yapo_cohort": cohort,
            "owner_probability_sort": -1,
            "owner_probability_title": "Cálculo pendiente",
            "owner_probability_display": display,
            "availability_display": "",
        })
        assert "Anunciante incierto" in rendered
        assert display not in rendered

    rendered_zero = template.render(item={
        "yapo_classification_indicator": indicator,
        "is_new_yapo_cohort": False,
        "owner_probability_sort": 0,
        "owner_probability_title": "Probabilidad válida de cero",
        "owner_probability_display": "0%",
        "availability_display": "",
    })
    assert "0%" in rendered_zero



def test_extraction_generation_is_provenance_not_capture_date():
    from api_captacion import captacion_extraction_generation, captacion_new_extraction_query
    versions = [
        "yapo-operational-v18-distinct-property-activity",
        "yapo-operational-v18.1-distinct-property-identity",
    ]
    for version in versions:
        current = {"origen": "yapo", "yapo_batch_classification": {"classifier_version": version}}
        assert captacion_extraction_generation(current) == "nueva"
        assert captacion_extraction_generation({**current, "origen": "YAPO.CL"}) == "nueva"
        assert captacion_extraction_generation({**current, "origen": "toctoc"}) == "anterior"
        for state in ("CLASSIFIED", "DISCOVERED_PENDING", "AD_REMOVED", None):
            assert captacion_extraction_generation({**current, "processing_state": state}) == "nueva"
    assert captacion_extraction_generation({"origen": "yapo", "created_at": "2026-12-11"}) == "anterior"
    assert captacion_extraction_generation({"origen": "yapo", "yapo_batch_classification": {"classifier_version": "legacy"}}) == "anterior"
    selector = captacion_new_extraction_query()
    assert selector["yapo_batch_classification.classifier_version"]["$in"] == versions
    assert set(selector) == {"origen", "yapo_batch_classification.classifier_version"}
    import re
    assert re.fullmatch(selector["origen"]["$regex"], "YAPO.CL", re.I)
    assert not re.fullmatch(selector["origen"]["$regex"], "YAPOXCL", re.I)


def test_extraction_indicator_and_filter_render():
    source = (ROOT / "templates" / "captacion_list.html").read_text(encoding="utf-8")
    Environment().from_string(source)
    start = source.index('<td data-label="Origen"><div class="mobile-cell-value">')
    end = source.index("</td>", start) + len("</td>")
    template = Environment().from_string(source[start:end])
    assert "Nueva extracción" in template.render(item={"portal_label": "Yapo", "extraction_generation": "nueva"})
    assert "Extracción anterior" in template.render(item={"portal_label": "Toctoc", "extraction_generation": "anterior"})
    assert 'name="extraccion"' in source
    assert 'data-filter-param="extraccion"' in source


def test_v18_assigned_without_legacy_markers_and_default_extraction():
    from api_captacion import captacion_extraction_generation, normalize_extraction_filter
    doc = {
        "origen": "yapo",
        "yapo_batch_classification": {"classifier_version": "yapo-operational-v18-distinct-property-activity"},
        "gestion": {"ejecutivo_asignado": "Hernán Castro"},
    }
    assert captacion_extraction_generation(doc) == "nueva"
    for field in ("yapo_local_processing_recovery", "yapo_operational_item_verified", "html_validation_status", "filter_status"):
        assert captacion_extraction_generation({**doc, field: None}) == "nueva"
    assert normalize_extraction_filter(None) == "nueva"
    assert normalize_extraction_filter("todos") == "todos"
    assert normalize_extraction_filter("anterior") == "anterior"
    assert normalize_extraction_filter("invalid") == "nueva"


def test_extraction_date_is_hidden_and_publication_date_preserved():
    source = (ROOT / "templates" / "captacion_list.html").read_text(encoding="utf-8")
    env = Environment()
    start = source.index('<td data-label="Origen"><div class="mobile-cell-value">')
    origin = env.from_string(source[start:source.index("</td>", start) + len("</td>")])
    start = source.index('<td class="text-center" data-label="Fecha / antigüedad">')
    date = env.from_string(source[start:source.index("</td>", start) + len("</td>")])
    item = {"portal_label": "Yapo", "extraction_generation": "nueva",
            "extraction_date_display": "11-12-2026", "fecha_str": "11-12-2026",
            "fecha_es_captura": True}
    same = origin.render(item=item) + date.render(item=item)
    assert "Nueva extracción" in same
    assert same.count("11-12-2026") == 1
    assert "Procesada:" not in same
    different = origin.render(item={**item, "extraction_date_display": "10-12-2026"})
    assert "Procesada:" not in different
    assert "10-12-2026" not in different
    assert "11-12-2026" in date.render(item=item)
    assert "Procesada:" not in origin.render(item={**item, "extraction_date_display": ""})
    assert "Procesada:" not in origin.render(item={**item, "extraction_generation": "anterior"})
    assert "Procesada:" not in origin.render(item={**item, "fecha_str": "S/I", "extraction_date_display": "10-12-2026"})


def test_new_extraction_origin_hides_internal_processing_date():
    source = (ROOT / "templates" / "captacion_list.html").read_text(encoding="utf-8")
    start = source.index('<td data-label="Origen"><div class="mobile-cell-value">')
    end = source.index("</td>", start) + len("</td>")
    template = Environment().from_string(source[start:end])
    rendered = template.render(item={"portal_label": "Yapo", "extraction_generation": "nueva", "extraction_date_display": "10-12-2026", "fecha_str": "04-11-2026"})
    assert "Nueva extracción" in rendered
    assert "Procesada:" not in rendered
    assert "10-12-2026" not in rendered


def test_new_yapo_hides_numeric_indicators_in_list_and_detail():
    list_source = (ROOT / "templates" / "captacion_list.html").read_text(encoding="utf-8")
    detail_source = (ROOT / "templates" / "captacion_detail.html").read_text(encoding="utf-8")
    start = list_source.index('<td class="text-center" data-label="Anunciante / indicador"')
    end = list_source.index("</td>", start) + len("</td>")
    template = Environment().from_string(list_source[start:end])
    start = detail_source.index("{% if prop.extraction_generation != 'nueva' %}")
    end = detail_source.index("{% endif %}", detail_source.index("{{ prop.owner_probability_display }}\n                </div>", start)) + len("{% endif %}")
    overlay = Environment().from_string(detail_source[start:end])
    indicator = {"visible": True, "css_class": "yapo-classification-indicator--owner-probable", "label": "Dueño probable", "title": "Clasificación vigente", "comparison_label": ""}
    for cohort in (True, False):
        for display, score in (("100% · heurística", 100), ("75%", 75), ("0%", 0), ("S/I", -1)):
            data = {"extraction_generation": "nueva", "is_new_yapo_cohort": cohort, "yapo_classification_indicator": indicator, "owner_probability_sort": score, "owner_probability_display": display, "owner_probability_title": "Puntaje heurístico", "availability_display": "No disponible"}
            rendered = template.render(item=data)
            assert "Dueño probable" in rendered
            assert "No disponible" in rendered
            assert display not in rendered
            assert "Puntaje heurístico" not in rendered
            assert "score-circle" not in overlay.render(prop=data)
    historical = dict(data, extraction_generation="anterior", owner_probability_display="100% · heurística", owner_probability_sort=100)
    assert "100% · heurística" in template.render(item=historical)
    assert "100% · heurística" in overlay.render(prop=historical)
