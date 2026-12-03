import csv
from pathlib import Path

from scrapers.scraper_yapo.reprocess_operational_batch_offline import _audit_html, _write_stratified_review_sample


def test_offline_audit_is_local_decision_ui_and_only_links_uncertain_photo(tmp_path):
    rows = [
        {"listing_id": "12345678", "title": "Casa", "images": ["https://photos.example.test/house.jpg"],
         "classification": {"state": "INCIERTO", "classification_filter": "3_TITLE_DESCRIPTION_RULES", "evidence": []}},
        {"listing_id": "23456789", "title": "Depto", "images": ["https://photos.example.test/other.jpg"],
         "classification": {"state": "CORREDOR_SEGURO", "classification_filter": "1_PUBLISHER_IDENTITY", "evidence": []}},
    ]
    path = tmp_path / "audit.html"
    _audit_html(rows, path, "batch_test")
    source = path.read_text(encoding="utf-8")
    assert "localStorage" in source and "Exportar CSV" in source
    assert "Página" in source and "page_number" in source
    assert "https://photos.example.test/house.jpg" in source
    assert "https://photos.example.test/other.jpg" not in source
    assert "<img" not in source.lower()


def test_review_sample_keeps_uncertain_and_draws_deterministic_filter_strata(tmp_path):
    rows = [
        {"listing_id": "1", "classification_previous": {"state": "INCIERTO"},
         "classification": {"state": "INCIERTO", "classification_filter": "3_TITLE_DESCRIPTION_RULES", "evidence": []}},
        {"listing_id": "2", "classification_previous": {"state": "CORREDOR_PROBABLE"},
         "classification": {"state": "CORREDOR_SEGURO", "classification_filter": "1_PUBLISHER_IDENTITY", "evidence": []}},
        {"listing_id": "3", "classification_previous": {"state": "INCIERTO"},
         "classification": {"state": "CORREDOR_SEGURO", "classification_filter": "2_MULTIPLE_PUBLISHER_ADS", "evidence": []}},
    ]
    path = tmp_path / "sample.csv"
    counts = _write_stratified_review_sample(rows, path)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        output = list(csv.DictReader(handle))
    assert len(output) == 3
    assert counts["all_owner_or_uncertain"] == 1
    assert counts["1_PUBLISHER_IDENTITY"] == 1
    assert counts["2_MULTIPLE_PUBLISHER_ADS"] == 1
    assert counts["3_TITLE_DESCRIPTION_RULES"] == 1
    assert len({row["listing_id"] for row in output}) == len(output)
    assert sum(counts[stage] for stage in (
        "1_PUBLISHER_IDENTITY", "2_MULTIPLE_PUBLISHER_ADS", "3_TITLE_DESCRIPTION_RULES"
    )) == len(output)


def test_broker_review_sample_covers_each_available_page_depth(tmp_path):
    rows = []
    for stage in ("1_PUBLISHER_IDENTITY", "2_MULTIPLE_PUBLISHER_ADS"):
        for listing_id, page in enumerate((2, 8, 15, 22), start=1):
            rows.append({"listing_id": f"{stage}-{listing_id}", "page_number": page,
                         "classification": {"state": "CORREDOR_SEGURO", "classification_filter": stage}})
    path = tmp_path / "sample.csv"
    _write_stratified_review_sample(rows, path)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        output = list(csv.DictReader(handle))
    assert len(output) == 8
    assert {row["page_depth_group"] for row in output} == {"1-5", "6-10", "11-20", "21-34"}
    for stage in ("1_PUBLISHER_IDENTITY", "2_MULTIPLE_PUBLISHER_ADS"):
        stage_rows = [row for row in output if row["stratum"] == stage]
        assert {row["page_depth_group"] for row in stage_rows} == {"1-5", "6-10", "11-20", "21-34"}
