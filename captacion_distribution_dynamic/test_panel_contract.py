from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "templates" / "captacion_dynamic_distribution.html"
WEBHOOK = ROOT / "webhook.py"


def test_distribution_panel_buttons_are_wired_to_expected_actions():
    html = HTML.read_text(encoding="utf-8")
    for button_id in (
        "refreshCatalog", "simulate", "confirm", "refreshAvailability",
        "historyButton", "copyDiagnostic",
    ):
        assert f'id="{button_id}"' in html
    for endpoint in (
        "/api/captacion/distribucion-dinamica/catalogo",
        "/api/captacion/distribucion-dinamica/simular",
        "/api/captacion/distribucion-dinamica/confirmar",
        "/api/captacion/distribucion-dinamica/actualizar-disponibilidad",
        "/api/captacion/distribucion-dinamica/historial",
    ):
        assert endpoint in html
    assert "$('simulate').onclick=" in html
    assert "$('confirm').onclick=" in html
    assert "$('refreshAvailability').onclick=" in html
    assert "$('historyButton').onclick=" in html
    assert "$('copyDiagnostic').onclick=" in html


def test_panel_never_confirms_without_explicit_preview_and_operator_confirmation():
    html = HTML.read_text(encoding="utf-8")
    assert '<button id="confirm" disabled>' in html
    assert "if(!preview?.token)return" in html
    assert "window.confirm(" in html
    confirm_call = html.index("'/api/captacion/distribucion-dinamica/confirmar'")
    handler = html.index("$('confirm').onclick=")
    simulate_handler = html.index("$('simulate').onclick=")
    assert simulate_handler < handler < confirm_call
    assert 'automation_enabled": False' in WEBHOOK.read_text(encoding="utf-8")


def test_webhook_exposes_yapo_distribution_routes_only_to_authenticated_view():
    source = WEBHOOK.read_text(encoding="utf-8")
    assert '@app.get("/captacion/distribucion-comercial"' in source
    paths = re.findall(r'@app\.(?:get|post)\("([^"]*distribucion-dinamica[^"]*)"', source)
    assert set(paths) == {
        "/api/captacion/distribucion-dinamica/catalogo",
        "/api/captacion/distribucion-dinamica/simular",
        "/api/captacion/distribucion-dinamica/confirmar",
        "/api/captacion/distribucion-dinamica/actualizar-disponibilidad",
        "/api/captacion/distribucion-dinamica/historial",
    }
