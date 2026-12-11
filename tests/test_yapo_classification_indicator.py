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
        "owner_probability_sort": 0,
        "owner_probability_title": "Sin probabilidad numérica",
        "owner_probability_display": "Sin probabilidad numérica",
    })

    assert "Anunciante incierto" in rendered
    assert "yapo-classification-indicator--uncertain" in rendered\n