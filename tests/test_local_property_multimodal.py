from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import socket
from pathlib import Path

from PIL import Image
import pytest

from chatbot.local_property_multimodal import (
    LocalPropertyMediaStore, SQLiteVisualRetriever, evaluate_rankings,
)
import owner_portal.property_media as property_media
from owner_portal.property_media import parse_public_property_page


def png_bytes(color=(40, 90, 140)):
    image = Image.new("RGB", (20, 12), color=color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def visual_payload():
    return {
        "space_type": "vista_exterior", "view_type": "mar",
        "visible_elements": ["horizonte", "agua"],
        "objective_description": "Vista exterior con horizonte y agua visible",
        "apparent_condition": None, "lighting": "Luz diurna",
        "apparent_style": None, "materials": [], "architectural_elements": [],
        "exterior_features": ["horizonte", "agua"], "uncertainties": [],
        "cannot_determine": [],
        "observable_features": [{"feature_key": "vista_mar", "value": True,
                                  "observation": "Se observa mar y horizonte",
                                  "evidence": "Agua y horizonte visibles en el encuadre"}],
        "evidence": [{"feature_key": "vista_mar", "observation": "Mar visible en la fotografía"}],
    }


class FakeVision:
    model_revision = "local-test-model@0123456789abcdef"

    def __init__(self):
        self.analysis_calls = 0
        self.image_encoding_calls = 0

    def analyze_image(self, image_bytes, *, prompt, schema):
        self.analysis_calls += 1
        return visual_payload()

    def encode_image(self, image_bytes):
        self.image_encoding_calls += 1
        return [3.0, 4.0]

    def encode_text(self, text):
        return [3.0, 4.0]


def add_gallery(store, payload=None, *, url="https://img.prop360.cl/propiedades/17392-main.jpg"):
    payload = payload or png_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    row = {"url": url, "final_url": url, "gallery_id": "property-gallery-17392",
           "source_attribute": "img-data-src", "position": 0,
           "property_identity": "procasa:17392", "property_code_match": True,
           "validation_status": "CONTENT_VALIDATED", "image_sha256": digest,
           "mime_type": "image/png", "width": 20, "height": 12,
           "size_bytes": len(payload), "http_status": 200}
    store.record_gallery("17392", page_url="https://www.procasa.cl/17392",
                         final_url="https://www.procasa.cl/17392", status="PARTIAL",
                         gallery_images=[row])
    return row, payload, digest


def test_synthetic_procasa_gallery_parser_scopes_and_deduplicates_images():
    fixture = Path(__file__).parent / "fixtures" / "procasa_property_gallery_synthetic.html"
    parsed = parse_public_property_page(fixture.read_text(encoding="utf-8"), property_code="17392")
    urls = [item["url"] for item in parsed["gallery_images"]]
    assert parsed["property_code_match"] is True
    assert parsed["gallery_completeness"] == "UNKNOWN"
    assert len(urls) >= 5
    assert all("17392" in url for url in urls)
    assert all("99999" not in url for url in urls)
    assert all("logo" not in url for url in urls)
    assert any("large.webp" in url for url in urls)


def test_gallery_parser_rejects_a_page_with_conflicting_canonical_identity():
    html = '<link rel="canonical" href="https://www.procasa.cl/other"><meta property="og:url" content="https://www.procasa.cl/17392">'
    result = parse_public_property_page(html, property_code="17392")
    assert result["property_code_match"] is False
    assert result["status"] == "IDENTITY_MISMATCH"


class FakePageVerifier:
    timeout = 1

    def __init__(self, html):
        self.html = html

    def verify(self, *_args, **_kwargs):
        return {"status": "CURRENT", "identity_verified": True, "http_status": 200,
                "final_url": "https://www.procasa.cl/17392", "page_html": self.html}

    def _policy_allows(self, *_args):
        return True, "OK", 2.0

    def _sleep_for_host(self, *_args):
        return None


class FakeImageResponse:
    def __init__(self, payload, *, status=200, content_type="image/png", final_url=None):
        self.status = status
        self.headers = {"Content-Type": content_type}
        self.payload = payload
        self.final_url = final_url or "https://img.prop360.cl/propiedades/17392-main.jpg"

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, count=-1):
        return self.payload[:count]

    def geturl(self):
        return self.final_url


def _verified_gallery_fixture():
    return ('<link rel="canonical" href="https://www.procasa.cl/17392">'
            '<meta property="og:url" content="https://www.procasa.cl/17392">'
            '<div class="property-gallery" data-property-code="17392">'
            '<img src="https://img.prop360.cl/propiedades/17392-main.jpg"></div>')


def run_mocked_gallery_fetch(monkeypatch, response, *, image_limit=1024):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs:
                        [(None, None, None, None, ("8.8.8.8", 0))])
    monkeypatch.setattr(property_media, "_public_dns_destination", lambda _host: True, raising=False)
    class Opener:
        def open(self, *_args, **_kwargs):
            return response
    monkeypatch.setattr("urllib.request.build_opener", lambda *_args: Opener())
    return property_media.fetch_verified_property_gallery_local(
        "17392", verifier=FakePageVerifier(_verified_gallery_fixture()), retries=0,
        max_image_bytes=image_limit, max_batch_bytes=1024, max_requests=10)


def test_gallery_fetch_validates_image_in_memory_and_does_not_persist(monkeypatch):
    result = run_mocked_gallery_fetch(monkeypatch,
                                      FakeImageResponse(png_bytes(), content_type="image/png"))
    assert result["status"] == "PARTIAL"
    image = result["gallery_images"][0]
    assert image["validation_status"] == "CONTENT_VALIDATED"
    assert image["image_bytes"] == png_bytes()
    assert image["width"] == 20 and image["height"] == 12
    assert "path" not in image and "file_path" not in image


@pytest.mark.parametrize(("payload", "content_type", "limit", "expected", "detail"), [
    (b"not an image", "image/png", 1024, "INVALID", "CORRUPT_OR_UNSUPPORTED_IMAGE"),
    (png_bytes(), "text/html", 1024, "INVALID", "CONTENT_TYPE_NOT_IMAGE"),
    (png_bytes(), "image/png", 1, "ERROR", None),
    (png_bytes(), "image/jpeg", 1024, "INVALID", "MIME_CONTENT_MISMATCH"),
])
def test_gallery_fetch_rejects_invalid_or_oversized_image(monkeypatch, payload, content_type,
                                                          limit, expected, detail):
    result = run_mocked_gallery_fetch(monkeypatch,
                                      FakeImageResponse(payload, content_type=content_type),
                                      image_limit=limit)
    image = result["gallery_images"][0]
    assert image["validation_status"] == expected
    if detail:
        assert image["policy_detail"] == detail
    assert "image_bytes" not in image


def test_gallery_fetch_rejects_untrusted_final_url(monkeypatch):
    result = run_mocked_gallery_fetch(monkeypatch,
        FakeImageResponse(png_bytes(), content_type="image/png",
                          final_url="https://evil.example/17392.jpg"))
    assert result["gallery_images"][0]["validation_status"] == "BLOCKED"
    assert result["gallery_images"][0]["policy_detail"] == "UNTRUSTED_FINAL_IMAGE_DESTINATION"


def test_gallery_fetch_distinguishes_http_block_from_deleted_page(monkeypatch):
    class BlockedVerifier(FakePageVerifier):
        def verify(self, *_args, **_kwargs):
            return {"status": "BLOCKED", "identity_verified": False, "http_status": 403,
                    "detail": "ACCESS_RESTRICTED"}
    result = property_media.fetch_verified_property_gallery_local(
        "17392", verifier=BlockedVerifier(""), retries=0)
    assert result["status"] == "BLOCKED"
    assert result["blocked"] is True
    assert result["gallery_images"] == []


def test_media_store_additive_gallery_cache_operation_scope_and_review(tmp_path):
    catalog = tmp_path / "catalog_operativo.db"
    with sqlite3.connect(catalog) as db:
        db.execute("CREATE TABLE existing_catalog_marker(value TEXT)")
        db.execute("INSERT INTO existing_catalog_marker VALUES('keep-me')")
    store = LocalPropertyMediaStore(catalog)
    source, image, digest = add_gallery(store)
    image_id = store.property_media("17392")["images"][0]["image_id"]
    provider = FakeVision()
    sale_key = "procasa:17392:venta"
    rent_key = "procasa:17392:arriendo"
    sale = store.analyze_image(image_id, image, provider, listing_key=sale_key)
    rent = store.analyze_image(image_id, image, provider, listing_key=rent_key)
    assert sale["cache_hit"] is False and rent["cache_hit"] is True
    assert provider.analysis_calls == 1
    assert store.cache_visual_embedding(image_id, image, provider, "vision-test@01234567")["cache_hit"] is False
    assert store.cache_visual_embedding(image_id, image, provider, "vision-test@01234567")["cache_hit"] is True
    assert provider.image_encoding_calls == 1
    sale_media = store.property_media("17392", listing_key=sale_key)
    rent_media = store.property_media("17392", listing_key=rent_key)
    assert len(sale_media["image_evidence"]) == 1
    assert len(rent_media["image_evidence"]) == 1
    evidence_id = sale_media["image_evidence"][0]["evidence_id"]
    reviewed = store.review_evidence(evidence_id, "confirm")
    assert reviewed["review_status"] == "CONFIRMED"
    assert store.property_media("17392", listing_key=rent_key)["image_evidence"][0]["review_status"] == "AUTOMATIC"
    with sqlite3.connect(catalog) as db:
        assert db.execute("SELECT value FROM existing_catalog_marker").fetchone()[0] == "keep-me"
        assert db.execute("SELECT COUNT(*) FROM procasa_image_analysis_cache").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM procasa_image_embeddings").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM procasa_image_history").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM procasa_media_snapshots").fetchone()[0] == 1
    assert source["image_sha256"] == digest


def test_image_hash_change_invalidates_previous_evidence_without_erasing_history(tmp_path):
    store = LocalPropertyMediaStore(tmp_path / "catalog.db")
    _, first, _ = add_gallery(store)
    image_id = store.property_media("17392")["images"][0]["image_id"]
    store.analyze_image(image_id, first, FakeVision(), listing_key="procasa:17392:venta")
    _, second, second_hash = add_gallery(store, png_bytes((200, 40, 10)))
    media = store.property_media("17392", listing_key="procasa:17392:venta")
    assert media["images"][0]["image_sha256"] == second_hash
    assert media["image_evidence"] == []
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM procasa_image_evidence").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM procasa_image_history WHERE change_kind='IMAGE_REFERENCE_UPDATED'").fetchone()[0] == 1


def test_partial_snapshot_never_retires_previous_gallery_references(tmp_path):
    store = LocalPropertyMediaStore(tmp_path / "catalog.db")
    add_gallery(store)
    store.record_gallery("17392", page_url="https://www.procasa.cl/17392",
                         final_url=None, status="BLOCKED", gallery_completeness="UNKNOWN")
    assert len(store.property_media("17392")["images"]) == 1


def test_complete_snapshot_can_retire_gallery_references(tmp_path):
    store = LocalPropertyMediaStore(tmp_path / "catalog.db")
    add_gallery(store)
    store.record_gallery("17392", page_url="https://www.procasa.cl/17392",
                         final_url="https://www.procasa.cl/17392", status="EMPTY",
                         gallery_completeness="COMPLETE")
    assert store.property_media("17392")["images"] == []
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT is_current FROM procasa_property_images").fetchone()[0] == 0


@pytest.mark.parametrize("url", [
    "https://user:secret@img.prop360.cl/propiedades/a.jpg",
    "https://evil.example/17392.jpg",
    "https://img.prop360.cl:444/propiedades/a.jpg",
    "https://img.prop360.cl/propiedades/a.jpg#fragment",
])
def test_store_rejects_untrusted_gallery_reference_or_redirect(tmp_path, url):
    store = LocalPropertyMediaStore(tmp_path / "catalog.db")
    image = {"url": "https://img.prop360.cl/propiedades/a.jpg", "gallery_id": "gallery",
             "source_attribute": "img-src", "property_identity": "procasa:17392",
             "property_code_match": True, "final_url": url}
    with pytest.raises(ValueError):
        store.record_gallery("17392", page_url="https://www.procasa.cl/17392",
                             final_url="https://www.procasa.cl/17392", status="PARTIAL",
                             gallery_images=[image])


def test_gallery_store_rejects_mismatched_property_code_and_external_page(tmp_path):
    store = LocalPropertyMediaStore(tmp_path / "catalog.db")
    with pytest.raises(ValueError):
        store.record_gallery("17392", page_url="https://www.procasa.cl/99999",
                             final_url=None, status="PARTIAL")
    image = {"url": "https://img.prop360.cl/propiedades/a.jpg", "gallery_id": "gallery",
             "source_attribute": "img-src", "property_identity": "procasa:99999",
             "property_code_match": True}
    with pytest.raises(ValueError):
        store.record_gallery("17392", page_url="https://www.procasa.cl/17392",
                             final_url=None, status="PARTIAL", gallery_images=[image])


def test_media_queue_deduplicates_persistently_and_attempts_count_job_runs(tmp_path):
    store = LocalPropertyMediaStore(tmp_path / "catalog.db")
    first = store.enqueue_refresh("17392")
    second = store.enqueue_refresh("17392")
    assert second["job_id"] == first["job_id"] and second["deduplicated"] is True
    store.update_job(first["job_id"], status="RUNNING")
    store.update_job(first["job_id"], status="RUNNING", checkpoint={"request": 1})
    assert store.media_job(first["job_id"])["attempts"] == 1
    assert store.recover_interrupted_jobs()["resumed"] == 1
    assert store.pending_jobs()[0]["job_id"] == first["job_id"]


def test_metrics_require_human_relevance_labels_and_compute_ranking_metrics():
    with pytest.raises(ValueError):
        evaluate_rankings({"q": ["p1"]}, {})
    result = evaluate_rankings({"q": ["p1", "p2"]}, {"q": {"p1": 2, "p2": 0, "p3": 1}})
    assert result["queries_evaluated"] == 1
    assert result["precision_at_5"] == 0.2
    assert result["recall_at_10"] == 0.5
    assert result["mrr"] == 1.0


def test_visual_retrieval_does_not_attach_procasa_images_to_external_same_code(tmp_path):
    store = LocalPropertyMediaStore(tmp_path / "catalog.db")
    _, image, _ = add_gallery(store)
    image_id = store.property_media("17392")["images"][0]["image_id"]
    provider = FakeVision()
    store.cache_visual_embedding(image_id, image, provider, "visual-v1")
    retriever = SQLiteVisualRetriever(store, provider, "visual-v1")
    external = {"listing_key": "yapo:17392", "property_code": "17392",
                "source_type": "YAPO", "operation": "VENTA",
                "listing_identity": "yapo:17392:VENTA"}
    procasa = {"listing_key": "procasa:17392:venta", "property_code": "17392",
               "source_type": "PROCASA", "operation": "VENTA",
               "listing_identity": "procasa:17392:VENTA"}
    assert retriever.rank("mar", [external]) == {}
    assert "procasa:17392:venta" in retriever.rank("mar", [external, procasa])
