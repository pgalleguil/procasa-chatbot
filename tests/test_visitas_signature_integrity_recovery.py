"""Regression tests: an OTP acceptance is not a completed signed PDF."""
from io import BytesIO

import pypdf

from services.pdf_generator_visitas import PDFGeneratorVisitas
from services.security_contracts import SecurityContracts


def test_signed_pdf_generated_with_pypdf_modern_writer():
    original = PDFGeneratorVisitas.generate_original_contract({
        "visita_code": "VIS-TEST-1234",
        "property_code": "17252",
        "cliente_nombre": "Cliente de prueba",
        "cliente_rut": "12345678-5",
        "property_tipo": "Departamento",
        "property_comuna": "Santiago",
        "property_region": "Metropolitana",
        "ejecutivo_nombre": "Ejecutivo de prueba",
    })
    evidence = {
        "visita_code": "89b0327e-e640-4acc-8064-e0f5293d1fe7",
        "contract_code": "VIS-TEST-1234",
        "server_timestamp": "2026-11-16T18:29:33.733057+00:00",
        "ip": "127.0.0.1",
        "user_agent": "Test suite",
        "original_hash": SecurityContracts.hash_document(original),
        "timeline_hash": "b" * 64,
        "scrolled_to_bottom": "Sí",
        "read_time_seconds": 42,
    }
    result = PDFGeneratorVisitas.generate_signed_contract(
        original,
        {"client_data": {"nombre": "Cliente de prueba", "rut": "12345678-5"}},
        evidence,
        "https://example.org/visitas/verify/VIS-TEST-1234",
    )
    pdf = pypdf.PdfReader(BytesIO(result))
    assert len(pdf.pages) >= 2
    last_page = pdf.pages[-1].extract_text()
    assert "CERTIFICADO DE FIRMA" in last_page
    assert "18:29:33" not in last_page or "15:29:33" in last_page
    assert evidence["original_hash"] in last_page
    assert "Página" in last_page
    assert SecurityContracts.hash_document(result) != SecurityContracts.hash_document(original)


def test_signature_requires_complete_persisted_evidence():
    from api_visitas import _signature_evidence_complete

    signature = {
        "status": "signed",
        "security": {
            "token_used": True,
            "original_hash": "a" * 64,
            "signed_hash": "b" * 64,
            "timeline_hash": "c" * 64,
            "server_hmac": "d" * 64,
            "signed_pdf_drive_id": "drive-file-id",
        },
    }
    assert _signature_evidence_complete(signature)
    signature["security"]["signed_hash"] = None
    assert not _signature_evidence_complete(signature)
    signature["security"]["signed_hash"] = "b" * 64
    signature["security"]["server_hmac"] = None
    assert not _signature_evidence_complete(signature)
    signature["security"]["server_hmac"] = "d" * 64
    signature["security"]["signed_pdf_drive_id"] = None
    assert not _signature_evidence_complete(signature)


def test_verification_template_is_fail_closed():
    from pathlib import Path

    page = (Path(__file__).parents[1] / "templates" / "visita_verify.html").read_text("utf-8")
    assert "{% if verification_valid %}" in page
    assert "Integridad documental no confirmada" in page
    assert "contract.status in" not in page


def test_visita_review_not_blocked_by_timer_or_scroll():
    from pathlib import Path

    page = (Path(__file__).parents[1] / "templates" / "visita_view.html").read_text("utf-8")
    assert "let timeLeft = 35" not in page
    assert "if (!scrolledToBottom)" not in page
    assert "const documentAccessible = pdfFullyRendered || externalPdfOpened;" in page
    assert 'id="open-original-pdf"' in page
    assert "typeof pdfjsLib === 'undefined'" in page
    assert "externalPdfOpened = true;" in page
    assert "checkIntent.disabled = !documentAccessible;" in page
    assert "checkTitular.disabled = !documentAccessible;" in page
    assert "checkTitular.checked && checkIntent.checked" in page
    assert "declaracion_explicita_pdf_externo" in page
    assert "declaracion_explicita_visor" in page
    assert "scrolled_to_bottom: scrolledToBottom" in page
    assert "/request-otp" in page
    assert "/verify-otp" in page
    assert "/accept" in page


def test_visita_has_only_one_pdf_download_control():
    import re
    from pathlib import Path

    page = (Path(__file__).parents[1] / "templates" / "visita_view.html").read_text("utf-8")
    links = re.findall(r'<a\b[^>]*href="/visitas/api/download/[^"]+"[^>]*>', page)
    assert len(links) == 1
    assert 'id="open-original-pdf"' in links[0]
    assert 'target="_blank"' in links[0]
    assert "link.getAttribute('href') !== pdfUrl" in page
    assert "externalPdfOpened = true;" in page
    assert "Ver en pantalla completa" not in page
    assert "fullscreen-mode" not in page
    assert "Abrir o descargar orden" in page


def test_visita_accessible_review_preserves_legal_text_and_brand():
    from pathlib import Path
    from jinja2 import Environment

    page = (Path(__file__).parents[1] / "templates" / "visita_view.html").read_text("utf-8")
    template = Environment(autoescape=True).from_string(page)
    for pilot in (False, True):
        html = template.render(
            contract={"visita_code": "VIS-TEST-1234", "pilot_test": pilot},
            token="test-token", token_expiry_iso="2026-12-16T13:58:28Z",
            is_signed=False, document_finalized=False,
        )
        assert 'src="/static/logo.png?v=1.0.1"' in html
        assert html.count('id="visit-pdf-viewer"') == 1
        assert html.count('id="open-original-pdf"') == 1
        assert html.count('id="pdf-container"') == 1
        assert html.index('id="mobile-pdf-slot"') < html.index('id="check-titular"')
        assert 'for="check-titular"' in html and 'for="check-intent"' in html
        assert 'autocomplete="one-time-code"' in html
        assert "Declaro ser el titular del número telefónico registrado para la firma de esta" in html
        if pilot:
            assert "PRUEBA TÉCNICA" in html
            assert "Esta es una prueba técnica. No genera comisiones, obligaciones comerciales ni una visita real." in html
            assert "Acepto realizar únicamente la prueba técnica" in html
        else:
            assert "Declaro haber revisado la orden de visita, acepto sus condiciones y reconozco que mi aceptación electrónica constituye mi firma conforme a la Ley 19.799." in html
            assert "Esta es una prueba técnica." not in html
    assert "timer-text" not in page
    assert "pageBadge.style.display = totalPages > 1 ? 'block' : 'none';" in page
    assert "const bothChecked = (pdfFullyRendered || externalPdfOpened) && checkTitular && checkTitular.checked && checkIntent.checked;" in page
    assert "btnRequestOtp.disabled = !bothChecked;" in page


def test_visita_moves_same_viewer_between_mobile_and_desktop():
    import shutil
    import subprocess
    from pathlib import Path

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to exercise the viewer placement JS")
    page = (Path(__file__).parents[1] / "templates" / "visita_view.html").read_text("utf-8")
    start = page.index('        const pdfViewer = document.getElementById("visit-pdf-viewer");')
    end = page.index("        const isSigned =", start)
    placement = page[start:end]
    harness = """
const assert = require('node:assert/strict');
const desktop = { insertBefore: (node, sibling) => { node.parentNode = desktop; } };
const mobile = { appendChild: (node) => { node.parentNode = mobile; } };
const viewer = { parentNode: desktop, before: (anchor) => { anchor.parentNode = desktop; anchor.nextSibling = viewer; } };
let listener;
const mq = { matches: true, addEventListener: (event, fn) => { listener = fn; } };
const document = {
    getElementById: (id) => id === 'visit-pdf-viewer' ? viewer : mobile,
    createComment: () => ({})
};
const window = { matchMedia: () => mq };
"""
    assertions = """
assert.equal(viewer.parentNode, mobile);
mq.matches = false;
listener();
assert.equal(viewer.parentNode, desktop);
mq.matches = true;
listener();
assert.equal(viewer.parentNode, mobile);
"""
    subprocess.run([node, "-e", harness + placement + assertions], check=True)


def test_visita_progress_has_one_label_and_retains_timezone():
    from pathlib import Path

    page = (Path(__file__).parents[1] / "templates" / "visita_view.html").read_text("utf-8")
    assert 'id="progress-label"' in page
    assert 'progress-fraction' not in page
    assert "Paso 1 de 3 — Revisión" in page
    assert "Paso 2 de 3 — Identificación" in page
    assert "Paso 3 de 3 — Firma" in page
    assert "timeZone: 'America/Santiago'" in page
    assert "(hora de Santiago)" in page
    assert 'src="/static/logo.png?v=1.0.1"' in page
