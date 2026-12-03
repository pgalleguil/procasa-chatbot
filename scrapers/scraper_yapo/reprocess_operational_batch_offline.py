"""Offline reparse/classification of one saved Yapo batch. No portal calls or Mongo writes."""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import random
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scrapers.scraper_yapo.classifier_rules import _confirmed_identity_values
from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.downloader import validate_html
from scrapers.scraper_yapo.extractor import extract_listing_fields
from scrapers.scraper_yapo.enrich import reconcile_surfaces
from scrapers.scraper_yapo.operational_classifier import TextAdjudicator, classify_operational_batch
from scrapers.scraper_yapo.quality import calculate_quality_score

LOCAL = Path(os.getenv("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "PROCASA" / "Yapo"
EXPECTED_BATCH = "operational_maipu_casa_uf3000_6000_20261202"


def parse_local_active(saved: list[dict[str, Any]], batch_id: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rows: list[dict[str, Any]] = []
    counts = Counter()
    for old in saved:
        if str(old.get("batch_id") or old.get("run_id") or "") != batch_id:
            continue
        if str(old.get("availability_status") or "").upper() != "ACTIVO":
            continue
        counts["active"] += 1
        if str(old.get("html_validation_status") or "").upper() != "OK":
            counts["previous_html_not_ok"] += 1
            continue
        path = Path(str(old.get("html_path") or old.get("html_source_path") or ""))
        if not path.is_file():
            counts["missing_html"] += 1
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        validation = validate_html(source)
        if validation.get("status") != "OK":
            counts["invalid_local_html"] += 1
            continue
        url = str(old.get("url") or old.get("canonical_url") or "")
        details = extract_listing_fields(source, source_url=url, include_images=True, include_listing_details=True)
        old_id, parsed_id = str(old.get("listing_id") or ""), str(details.get("listing_id") or "")
        if old_id and parsed_id and old_id != parsed_id:
            counts["listing_id_mismatch"] += 1
            continue
        previous_details = old.get("details") if isinstance(old.get("details"), dict) else {}
        for field in ("publisher_profile_context", "publisher_history"):
            if previous_details.get(field) and not details.get(field):
                details[field] = previous_details[field]
            elif old.get(field) and not details.get(field):
                details[field] = old[field]
        details["tipo_propiedad"] = old.get("tipo_propiedad") or old.get("property_type") or ""
        reconcile_surfaces(details)
        row = {**old, **details}
        # Keep the timestamped availability observation from the pilot. Parsing
        # cached HTML does not establish present-day availability.
        for field in ("availability_status", "availability_checked_at", "availability_source", "availability_evidence",
                      "current_resolved_url", "current_canonical_url", "availability_url_changed", "batch_id", "run_id",
                      "filter_status", "filter_validation", "search_commune", "search_operation", "search_property_type",
                      "page_number", "listing_id", "url", "html_path", "mongo_existing_match"):
            if field in old:
                row[field] = old[field]
        row["canonical_url"] = str(details.get("canonical_url") or old.get("canonical_url") or url)
        row["html_validation_status"] = "OK"
        row["historic_html_snapshot_used"] = True
        row["details"] = details
        row["description"] = str(details.get("description") or details.get("descripcion") or "")
        row["descripcion"] = row["description"]
        row["descripcion_len"] = len(row["description"])
        row["body_text_len"] = len(row["description"])
        row["extraction_issues"] = list(dict.fromkeys([*(old.get("extraction_issues") or []), *(details.get("surface_validation_issues") or []), *(["description_marked_truncated"] if details.get("descripcion_is_truncated") else [])]))
        row["publicador_visible"] = str(details.get("publicador_visible") or details.get("contact_name") or "")
        row["seller_profile_id"] = str(details.get("seller_profile_id") or old.get("seller_profile_id") or "")
        row["classification_previous"] = old.get("classification") or {}
        row["quality_score"] = calculate_quality_score(row).get("quality_score")
        rows.append(row)
        counts["html_reparsed"] += 1
    return rows, dict(counts)


def read_only_registry_matches(rows: list[dict[str, Any]], config: AppConfig) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """One read-only registry snapshot shared by live and offline classification."""
    from scrapers.scraper_yapo.national_registry import read_registry, NATIONAL, TEAM
    profiles = len({str(row.get("seller_profile_id")) for row in rows if row.get("seller_profile_id")})
    def unavailable(status, error_type=None):
        metrics = {"status": status, "profiles_considered": profiles,
                   "registry_matches": 0, "conflicts": 0, "mongo_writes": 0,
                   "collections": [NATIONAL, TEAM]}
        if error_type:
            metrics["error_type"] = error_type
        return ([{"available": False, "matched": False,
                  "match_type": "REGISTRY_UNAVAILABLE"} for _ in rows], metrics)
    if not config.mongo_uri:
        return unavailable("not_configured")
    client = None
    try:
        from pymongo import MongoClient, ReadPreference
        from pymongo.read_concern import ReadConcern
        client = MongoClient(config.mongo_uri, read_preference=ReadPreference.PRIMARY,
                             serverSelectionTimeoutMS=15000, connectTimeoutMS=10000,
                             appname="procasa-yapo-read-only-identity-audit")
        db = client.get_database("URLS", read_preference=ReadPreference.PRIMARY,
                                 read_concern=ReadConcern("majority"))
        safe, snapshot = read_registry(db, rows)
        return safe, {"status": "read_only", "profiles_considered": profiles,
                      "registry_matches": sum(bool(x["matched"] and x["entity_type"] == "BROKER" and x["active"]) for x in safe),
                      "conflicts": sum(bool(x["conflict"]) for x in safe),
                      "read_preference": "primary", "mongo_writes": 0, **snapshot}
    except Exception as exc:
        return unavailable("unavailable", type(exc).__name__)
    finally:
        if client is not None:
            client.close()


def read_only_publisher_history(rows: list[dict[str, Any]], config: AppConfig) -> dict[str, Any]:
    """Attach exact-profile history from URLS.propiedades_captacion using reads only."""
    profiles = sorted({str(row.get("seller_profile_id") or "").strip()
                       for row in rows if str(row.get("seller_profile_id") or "").strip().isdigit()})
    metrics = {"status": "not_configured", "profiles_queried": 0, "records_returned": 0,
               "documents_with_history": 0, "read_only": True, "mongo_writes": 0,
               "database": "URLS", "collection": "propiedades_captacion", "window_days": 90}
    if not profiles or not config.mongo_uri:
        return metrics
    client = None
    try:
        from pymongo import MongoClient, ReadPreference
        from pymongo.read_concern import ReadConcern
        from dataclasses import replace
        from scrapers.scraper_yapo.mongo_store import MongoStore
        client = MongoClient(config.mongo_uri, read_preference=ReadPreference.PRIMARY,
                             readConcernLevel="majority", serverSelectionTimeoutMS=15000,
                             connectTimeoutMS=10000,
                             appname="procasa-yapo-v18-read-only-publisher-history")
        database = client.get_database("URLS", read_concern=ReadConcern("majority"))
        read_config = replace(config, mongo_db="URLS", mongo_collection="propiedades_captacion")
        store = MongoStore(read_config, client={"URLS": database})
        history = store.publisher_history_batch(profiles, window_days=90)
        returned = sum(len(value or []) for value in history.values())
        documents_with_history = sum(bool(value) for value in history.values())
        for row in rows:
            profile_id = str(row.get("seller_profile_id") or "").strip()
            if profile_id not in history:
                continue
            prior = row.get("publisher_history") or (row.get("details") or {}).get("publisher_history") or []
            merged = {str(item.get("listing_id") or ""): dict(item) for item in prior if isinstance(item, dict) and item.get("listing_id")}
            for item in history.get(profile_id) or []:
                ad_id = str(item.get("listing_id") or "")
                if not ad_id.isdigit() or ad_id == str(row.get("listing_id") or ""):
                    continue
                # Keep the persisted observation timestamp and status; never
                # present an old ACTIVO value as a present-day portal check.
                item = dict(item)
                item["observed_at"] = item.get("processed_at")
                item["history_only"] = True
                merged[ad_id] = item
            row["publisher_history"] = list(merged.values())
            row.setdefault("details", {})["publisher_history"] = row["publisher_history"]
        metrics.update(status="read_only", profiles_queried=len(profiles),
                       records_returned=returned, documents_with_history=documents_with_history,
                       read_preference="primary", read_concern="majority", mongo_writes=0)
        return metrics
    except Exception as exc:
        metrics.update(status="unavailable", profiles_queried=len(profiles),
                       error_type=type(exc).__name__)
        return metrics
    finally:
        if client is not None:
            client.close()


def _write_random_review_sample(rows: list[dict[str, Any]], path: Path) -> dict[str, Any]:
    """Create an independent-review queue; it does not constitute human labels."""
    import csv
    targets = (("DUEÑO_PROBABLE", 20), ("INCIERTO", 5),
               ("CORREDOR_SEGURO", 5), ("CORREDOR_PROBABLE", 5))
    by_state = {state: [row for row in rows
                        if str((row.get("classification") or {}).get("state") or "") == state]
                for state, _ in targets}
    rng = random.SystemRandom()
    sample, counts, shortfalls = [], {}, {}
    for state, target in targets:
        available = sorted(by_state[state], key=lambda row: str(row.get("listing_id") or ""))
        selected = rng.sample(available, min(target, len(available)))
        counts[state] = len(selected)
        shortfalls[state] = max(0, target - len(selected))
        sample.extend((state, row) for row in selected)
    fields = ["automatic_state", "listing_id", "seller_profile_id", "classification_filter",
              "previous_state", "url", "reason", "human_label"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for state, row in sample:
            classification = row.get("classification") or {}
            writer.writerow({"automatic_state": state, "listing_id": row.get("listing_id") or "",
                             "seller_profile_id": row.get("seller_profile_id") or "",
                             "classification_filter": classification.get("classification_filter") or "",
                             "previous_state": (row.get("classification_previous") or {}).get("state") or "",
                             "url": row.get("canonical_url") or row.get("url") or "",
                             "reason": classification.get("reason") or classification.get("classification_reason") or "",
                             "human_label": ""})
    return {"counts": counts, "shortfalls": shortfalls, "size": len(sample),
            "selection": "SystemRandom, stratified by automatic classification",
            "independent_human_labels": 0}


def _write_filter2_audit(rows: list[dict[str, Any]], path: Path) -> dict[str, Any]:
    """Write a per-listing local audit of the previous V17 F2 cohort."""
    import csv
    selected = []
    for row in rows:
        previous = row.get("classification_previous") or {}
        if previous.get("classification_filter") != "2_MULTIPLE_PUBLISHER_ADS":
            continue
        current = row.get("classification") or {}
        activity = current.get("property_activity_audit") or {}
        distinct = activity.get("distinct") or []
        duplicates = activity.get("duplicates") or []
        unknown = activity.get("unknown") or []
        changed = previous.get("state") != current.get("state") or previous.get("classification_filter") != current.get("classification_filter")
        selected.append({
            "listing_id": str(row.get("listing_id") or ""),
            "seller_profile_id": str(row.get("seller_profile_id") or ""),
            "additional_listing_ids": sorted({str(x.get("listing_id") or "") for x in [*distinct, *duplicates, *unknown] if x.get("listing_id")}),
            "distinct_listing_ids": [str(x.get("listing_id") or "") for x in distinct],
            "duplicate_listing_ids": [str(x.get("listing_id") or "") for x in duplicates],
            "unknown_listing_ids": [str(x.get("listing_id") or "") for x in unknown],
            "attributed_count": int(activity.get("attributed_count") or 0),
            "distinct_count": len(distinct), "duplicate_count": len(duplicates), "unknown_count": len(unknown),
            "unresolved": bool(activity.get("unresolved")),
            "rail_identity_verified": bool(activity.get("rail_identity_verified")),
            "evidence": activity,
            "previous_state": previous.get("state") or "",
            "previous_filter": previous.get("classification_filter") or "",
            "new_state": current.get("state") or "",
            "new_filter": current.get("classification_filter") or "",
            "changed": changed,
            "change_reason": (current.get("reason") or current.get("classification_reason") or "") if changed else "sin cambio de clasificación",
            "html_description_chars": len(str(row.get("description") or "")),
            "html_reparsed": bool(row.get("historic_html_snapshot_used")),
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(selected, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    csv_path = path.with_suffix(".csv")
    with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
        fields = ["listing_id", "seller_profile_id", "additional_listing_ids", "distinct_listing_ids",
                  "duplicate_listing_ids", "unknown_listing_ids", "distinct_count", "duplicate_count",
                  "unknown_count", "unresolved", "rail_identity_verified", "previous_state", "new_state",
                  "previous_filter", "new_filter", "changed", "change_reason"]
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in selected:
            writer.writerow({key: json.dumps(row[key], ensure_ascii=False) if isinstance(row[key], (list, dict)) else row[key]
                             for key in fields})
    profiles = {row["seller_profile_id"] for row in selected if row["seller_profile_id"]}
    return {"previous_v17_f2_count": len(selected), "profiles_in_cohort": len(profiles),
            "reclassified_count": sum(row["changed"] for row in selected),
            "distinct_comparison_count": sum(row["distinct_count"] for row in selected),
            "duplicate_comparison_count": sum(row["duplicate_count"] for row in selected),
            "unknown_comparison_count": sum(row["unknown_count"] for row in selected),
            "unresolved_listing_count": sum(row["unresolved"] for row in selected),
            "json_path": str(path), "csv_path": str(csv_path)}


def _audit_html(rows: list[dict[str, Any]], path: Path, batch_id: str) -> None:
    cards = []
    for row in rows:
        result = row.get("classification") or {}
        state = str(result.get("state") or "INCIERTO")
        url = str(row.get("canonical_url") or row.get("url") or "")
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in {"www.yapo.cl", "yapo.cl"}:
            url = ""
        profile_url = str(row.get("seller_profile_url") or "")
        profile_parsed = urlparse(profile_url)
        if profile_parsed.scheme != "https" or profile_parsed.hostname not in {"www.yapo.cl", "yapo.cl"}:
            profile_url = ""
        evidence = result.get("evidence") or []
        if isinstance(evidence, str):
            evidence = [evidence]
        photos = row.get("images") or row.get("image_urls") or []
        first_photo = ""
        if state == "INCIERTO" and photos:
            first = photos[0]
            first_photo = str(first.get("url") or first.get("src") or "") if isinstance(first, dict) else str(first)
            image = urlparse(first_photo)
            if image.scheme != "https" or not image.hostname or image.hostname in {"yapo.cl", "www.yapo.cl"}:
                first_photo = ""
        profile = row.get("publisher_profile_context") or {}
        count = profile.get("distinct_listing_count") or profile.get("observed_listing_count") or len(profile.get("local_batch_listing_ids") or [])
        activity = result.get("property_activity_audit") or {}
        for label, key in (("inmueble distinto", "distinct"), ("posible republicación", "duplicates"),
                           ("comparación no resuelta", "unknown")):
            for candidate in activity.get(key) or []:
                facts = candidate.get("property_facts") or {}
                summary = ", ".join(str(facts.get(field)) for field in
                                    ("location", "category", "operation", "bedrooms", "bathrooms", "built_area_m2", "total_area_m2", "card_area_m2")
                                    if facts.get(field) not in (None, "", {}))
                evidence.append(f"F2 {label}: anuncio {candidate.get('listing_id')}; {candidate.get('reason')}; fuentes={','.join(candidate.get('sources') or [])}; datos={summary or 'insuficientes'}")
        publisher = row.get("publicador_visible") or row.get("contact_name") or ""
        profile_id = str(row.get("seller_profile_id") or "")
        if profile_id:
            publisher = f"{publisher} [perfil {profile_id}]"
        cards.append({"id": str(row.get("listing_id") or ""), "publisher": publisher,
                      "url": url, "profile_url": profile_url, "other_ads_count": max(0, int(count or 0)-1),
                      "title": row.get("title") or "", "description": row.get("description") or "",
                      "commune": row.get("comuna") or row.get("search_commune") or "",
                      "page_number": row.get("page_number") or "",
                      "price": row.get("price_value") or row.get("price") or row.get("precio_raw") or "",
                      "currency": row.get("price_currency") or row.get("precio_moneda_original") or "",
                      "date": row.get("fecha_publicacion") or row.get("fecha_publicacion_raw") or "",
                      "previous": (row.get("classification_previous") or {}).get("state") or "", "state": state,
                      "filter": result.get("classification_filter") or "", "reason": result.get("reason") or result.get("classification_reason") or "",
                      "evidence": [str(x.get("quote") or x.get("fragment") or x) if isinstance(x, dict) else str(x) for x in evidence],
                      "availability": row.get("availability_status") or "NO_VERIFICADO",
                      "availability_checked_at": row.get("availability_checked_at") or "", "photo_url": first_photo})
    payload = json.dumps(cards, ensure_ascii=False).replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    escaped_batch = html.escape(batch_id, quote=True)
    page = f'''<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Auditoría Yapo</title><style>
body{{font:15px system-ui;margin:0;background:#f1f5f9;color:#172033}}header{{background:#102344;color:white;padding:20px 5vw;position:sticky;top:0}}main{{max-width:1100px;margin:22px auto;padding:0 16px}}.card,.tools{{background:white;border:1px solid #d7e0eb;border-radius:12px;padding:16px;margin:12px 0}}.meta{{font-size:13px;color:#52657a}}.evidence{{background:#f6f8fb;border-left:3px solid #94a3b8;padding:8px;margin:6px 0}}.decision{{display:flex;gap:7px;flex-wrap:wrap}}button{{border:0;border-radius:7px;padding:9px 12px;cursor:pointer}}button.active{{background:#155e75;color:white}}textarea{{width:100%;min-height:60px}}a{{color:#075985}}</style>
<header><h1>Auditoría humana independiente · PROCASA / Yapo</h1>{escaped_batch} · {len(cards)} fichas locales</header><main><section class="tools"><label>Clasificación <select id="filter"><option value="">Todas</option><option>CORREDOR_SEGURO</option><option>CORREDOR_PROBABLE</option><option>DUEÑO_PROBABLE</option><option>DUEÑO_SEGURO</option><option>INCIERTO</option></select></label> <button id="export">Exportar CSV</button><p>Decisiones guardadas localmente en este navegador. No modifica Mongo. La disponibilidad es la observación almacenada del piloto. Las fotos de inciertos se muestran como enlace y no se descargan durante esta auditoría.</p><b id="count"></b></section><section id="list"></section></main>
<script>const rows={payload},key='procasa-yapo-audit-{escaped_batch}';function load(){{try{{return JSON.parse(localStorage.getItem(key)||'{{}}')}}catch{{return {{}}}}}}const esc=s=>String(s??'').replace(/[&<>\"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}}[c]));function draw(){{let d=load(),f=document.getElementById('filter').value,root=document.getElementById('list');root.replaceChildren();for(const r of rows){{if(f&&f!==r.state)continue;let e=document.createElement('article');e.className='card';let link=r.url?`<a target="_blank" rel="noopener" href="${{esc(r.url)}}">Anuncio</a>`:'Enlace no disponible';let prof=r.profile_url?` · <a target="_blank" rel="noopener" href="${{esc(r.profile_url)}}">Perfil</a>`:'';let img=r.photo_url?`<p>Foto (solo incierto): <a target="_blank" rel="noopener" href="${{esc(r.photo_url)}}">abrir primera foto</a></p>`:'';let ev=(r.evidence||[]).map(x=>`<div class="evidence">${{esc(x)}}</div>`).join('');e.innerHTML=`<div class="meta">Página ${{esc(r.page_number)}} · ID ${{esc(r.id)}} · ${{esc(r.commune)}} · ${{esc(r.price)}} ${{esc(r.currency)}} · disponibilidad ${{esc(r.availability)}} ${{esc(r.availability_checked_at)}}</div><h2>${{esc(r.title)}}</h2><div class="meta">Publicador: ${{esc(r.publisher)}} · otros anuncios observados: ${{esc(r.other_ads_count)}}<br>${{link}}${{prof}} · anterior: ${{esc(r.previous)}} · nueva: <b>${{esc(r.state)}}</b> · filtro ${{esc(r.filter)}} · ${{esc(r.date)}}</div><details><summary>Descripción y evidencia</summary><p>${{esc(r.description)}}</p><p><b>Motivo:</b> ${{esc(r.reason)}}</p>${{ev}}</details>${{img}}<div class="decision">${{['Propietario','Corredor','Incierto','No disponible',''].map(v=>`<button data-v="${{v}}" class="${{(d[r.id]||'')===v&&v?'active':''}}">${{v||'Limpiar'}}</button>`).join('')}}</div>`;e.onclick=x=>{{let b=x.target.closest('button[data-v]');if(!b)return;d=load();if(b.dataset.v)d[r.id]=b.dataset.v;else delete d[r.id];localStorage.setItem(key,JSON.stringify(d));draw();}};root.append(e);}}document.getElementById('count').textContent=Object.keys(d).length+' decisiones registradas de '+rows.length;}}document.getElementById('filter').onchange=draw;document.getElementById('export').onclick=()=>{{let d=load(),cols=['id','publisher','url','state','previous','filter','reason','decision'],q=v=>'"'+String(v??'').replaceAll('"','""')+'"';let csv=[cols.join(','),...rows.map(r=>cols.map(k=>q(k==='decision'?d[r.id]||'':r[k])).join(','))].join('\\r\\n'),a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\\ufeff'+csv],{{type:'text/csv;charset=utf-8'}}));a.download='auditoria_yapo_decisiones.csv';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);}};draw();</script></html>'''
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding="utf-8")


def _coverage(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    fields = {
        "price_currency": lambda r: bool(r.get("price_value") or r.get("precio_original_num")) and bool(r.get("price_currency") or r.get("precio_moneda_original")),
        "address": lambda r: bool(r.get("direccion_exacta")),
        "surface": lambda r: bool(r.get("m2_construidos") or r.get("m2_totales") or r.get("superficie_total") or r.get("superficie_util")),
        "description": lambda r: bool(str(r.get("description") or "").strip()),
        "photos": lambda r: bool(r.get("images") or r.get("image_urls")),
        "publisher_identity": lambda r: bool(r.get("publicador_visible") or r.get("contact_name")),
        "contact_button": lambda r: bool(r.get("contact_button_available")),
        "usable_contact_data": lambda r: bool(r.get("contact_data_available") or r.get("contact_phone_data_available") or r.get("contact_email_data_available") or r.get("contact_whatsapp_data_available")),
        "listing_link": lambda r: bool(str(r.get("canonical_url") or r.get("url") or "").startswith("https://www.yapo.cl/")),
        "stored_availability_check": lambda r: bool(r.get("availability_status") == "ACTIVO" and r.get("availability_checked_at")),
    }
    total = len(rows)
    return {name: {"present": n, "missing": total-n, "coverage_percent": round(100*n/total, 2) if total else 0}
            for name, predicate in fields.items() for n in [sum(bool(predicate(row)) for row in rows)]}


def _write_stratified_review_sample(rows: list[dict[str, Any]], path: Path) -> dict[str, int]:
    """Deterministic triage sample; deliberately not treated as a precision sample."""
    strata: dict[str, list[dict[str, Any]]] = {"1_PUBLISHER_IDENTITY": [], "2_MULTIPLE_PUBLISHER_ADS": [], "3_TITLE_DESCRIPTION_RULES": []}
    forced: dict[str, dict[str, Any]] = {}
    for row in rows:
        result = row.get("classification") or {}
        stage = str(result.get("classification_filter") or "")
        if stage in strata:
            strata[stage].append(row)
        if str(result.get("state") or "") in {"DUEÑO_PROBABLE", "DUEÑO_SEGURO", "INCIERTO"}:
            forced[str(row.get("listing_id") or "")] = row
    selected: dict[str, tuple[dict[str, Any], str]] = {}
    def stable_order(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(candidates, key=lambda row: hashlib.sha256(
            f"procasa-yapo-20261202|{row.get('listing_id') or ''}".encode("utf-8")
        ).hexdigest())
    def depth_group(row: dict[str, Any]) -> str:
        try:
            page_number = int(row.get("page_number") or 0)
        except (TypeError, ValueError):
            page_number = 0
        for label, low, high in (("1-5", 1, 5), ("6-10", 6, 10), ("11-20", 11, 20), ("21-34", 21, 34)):
            if low <= page_number <= high:
                return label
        return "other"

    for stage, candidates in strata.items():
        ordered = stable_order(candidates)
        if stage == "3_TITLE_DESCRIPTION_RULES":
            chosen = ordered
        else:
            # Include every available depth band for each deterministic broker
            # filter sample, with up to three per band, then backfill to 12.
            chosen = []
            for label in ("1-5", "6-10", "11-20", "21-34"):
                chosen.extend([row for row in ordered if depth_group(row) == label][:3])
            chosen_ids = {str(row.get("listing_id") or "") for row in chosen}
            for row in ordered:
                if len(chosen) >= 12:
                    break
                if str(row.get("listing_id") or "") not in chosen_ids:
                    chosen.append(row)
                    chosen_ids.add(str(row.get("listing_id") or ""))
        for row in chosen:
            selected.setdefault(str(row.get("listing_id") or ""), (row, stage))
    for listing_id, row in forced.items():
        selected.setdefault(listing_id, (row, "all_owner_or_uncertain"))
    path.parent.mkdir(parents=True, exist_ok=True)
    counts = Counter()
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["listing_id", "stratum", "page_number", "page_depth_group",
                                                    "previous_state", "new_state", "decision", "url", "reason", "evidence"])
        writer.writeheader()
        for listing_id, (row, stratum) in sorted(selected.items()):
            classification = row.get("classification") or {}
            writer.writerow({
                "listing_id": listing_id, "stratum": stratum,
                "page_number": row.get("page_number") or "", "page_depth_group": depth_group(row),
                "previous_state": (row.get("classification_previous") or {}).get("state") or "",
                "new_state": classification.get("state") or "",
                "decision": "", "url": row.get("canonical_url") or row.get("url") or "",
                "reason": classification.get("reason") or classification.get("classification_reason") or "",
                "evidence": " | ".join(str(item.get("quote") or item.get("fragment") or item) if isinstance(item, dict) else str(item)
                                        for item in classification.get("evidence") or []),
            })
            counts[stratum] += 1
    # This is an overlapping coverage metric: uncertain/owner rows are also
    # assigned to their primary filter stratum when already selected there.
    counts["all_owner_or_uncertain"] = len(set(forced) & set(selected))
    return dict(counts)


def reprocess_batch(input_path: Path, output_dir: Path, *, batch_id: str, use_deepseek: bool = False,
                    max_ai_calls: int = 0, max_ai_budget_usd: float = 0.0) -> dict[str, Any]:
    started = time.perf_counter()
    saved = json.loads(input_path.read_text(encoding="utf-8"))
    if not isinstance(saved, list):
        raise ValueError("El JSON de entrada debe ser un arreglo de publicaciones.")
    config = AppConfig()
    config.mongo_db = "URLS"
    config.mongo_collection = "propiedades_captacion"
    rows, parse_counts = parse_local_active(saved, batch_id)
    registry, registry_metrics = read_only_registry_matches(rows, config)
    for row, match in zip(rows, registry):
        row["broker_registry_match"] = match
        row["details"]["broker_registry_match"] = match
    history_metrics = read_only_publisher_history(rows, config)
    # Legacy CLI options remain parseable, but V13 is rules-only.
    use_deepseek = False
    adjudicator = None
    inputs = [{**(row.get("details") or {}), **{k: v for k, v in row.items() if k not in {"details", "classification_previous"}}} for row in rows]
    before = dict(Counter(str((row.get("classification_previous") or {}).get("state") or "SIN_CLASIFICAR") for row in rows))
    results = classify_operational_batch(inputs, adjudicator=adjudicator)
    for row, result in zip(rows, results):
        row["classification"] = result or {"state": "INCIERTO", "reason": "Clasificación pendiente.", "evidence": []}
        row["classification_evidence"] = row["classification"].get("evidence") or []
        row["classification_filter"] = row["classification"].get("classification_filter") or ""
        row["quality_score"] = calculate_quality_score(row).get("quality_score")
        row["quality_score_note"] = "Integridad documental; no es probabilidad de propietario."
    after = dict(Counter(str((row.get("classification") or {}).get("state") or "SIN_CLASIFICAR") for row in rows))
    by_id = {str(row.get("listing_id") or ""): row for row in rows}
    transitions = Counter()
    for old in saved:
        if old.get("batch_id") == batch_id and old.get("availability_status") == "ACTIVO":
            fresh = by_id.get(str(old.get("listing_id") or ""))
            if fresh:
                transitions[f"{(old.get('classification') or {}).get('state') or 'SIN_CLASIFICAR'} -> {(fresh.get('classification') or {}).get('state') or 'SIN_CLASIFICAR'}"] += 1
    filters = dict(Counter(str((row.get("classification") or {}).get("classification_filter") or "SIN_FILTRO") for row in rows))
    identity_sources = dict(Counter(
        str((row.get("classification") or {}).get("source") or "SIN_FUENTE")
        for row in rows if (row.get("classification") or {}).get("classification_filter") == "1_PUBLISHER_IDENTITY"
    ))
    profile_counts = {
        stage: len({str(row.get("seller_profile_id")) for row in rows
                    if (row.get("classification") or {}).get("classification_filter") == stage and row.get("seller_profile_id")})
        for stage in ("1_PUBLISHER_IDENTITY", "2_MULTIPLE_PUBLISHER_ADS", "3_TITLE_DESCRIPTION_RULES")
    }
    changed = sum(
        str((row.get("classification_previous") or {}).get("state") or "") != str((row.get("classification") or {}).get("state") or "")
        for row in rows
    )
    metadata_incomplete_multi_ads = sum(
        bool((row.get("classification") or {}).get("distinct_property_metadata_incomplete")) for row in rows
    )
    scores = [float(row["quality_score"]) for row in rows if isinstance(row.get("quality_score"), (float, int))]
    coverage = _coverage(rows)
    random_review_path = output_dir/"human_review_random_stratified.csv"
    random_review = _write_random_review_sample(rows, random_review_path)
    f2_audit = _write_filter2_audit(rows, output_dir/"filter2_v17_to_v18_audit.json")
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(), "batch_id": batch_id,
        "input_filename": input_path.name, "source_rows": len(saved), "scope_active": parse_counts.get("active", 0),
        "html_reparsed": parse_counts.get("html_reparsed", 0), "parse_counts": parse_counts,
        "availability_counts": dict(Counter(str(r.get("availability_status") or "NO_VERIFICADO") for r in rows)),
        "availability_note": "Estado y hora preservados del chequeo del piloto; el HTML guardado no se usa como chequeo actual.",
        "classification_before": before, "classification_after": after, "classification_transitions": dict(transitions),
        "classification_changed": changed, "decisive_filters": filters, "identity_evidence_sources": identity_sources,
        "distinct_profiles_by_filter": profile_counts, "multiple_ad_metadata_incomplete": metadata_incomplete_multi_ads,
        "mongo_publisher_history": history_metrics,
        "previous_v17_filter2_audit": f2_audit,
        "human_review_random_sample": random_review,
        "registry_audit": registry_metrics,
        "quality_score_average": round(sum(scores)/len(scores), 2) if scores else None,
        "quality_score_definition": "Integridad, identidad, disponibilidad y calidad de extracción; independiente de probabilidad de propietario.",
        "field_coverage": coverage,
        "deepseek": {"enabled": use_deepseek, "calls": adjudicator.calls if adjudicator else 0,
                     "cache_hits": adjudicator.cache_hits if adjudicator else 0, "errors": adjudicator.errors if adjudicator else 0,
                     "prompt_tokens": adjudicator.prompt_tokens if adjudicator else 0,
                     "completion_tokens": adjudicator.completion_tokens if adjudicator else 0,
                     "cached_prompt_tokens": adjudicator.cached_prompt_tokens if adjudicator else 0,
                     "cached_completion_tokens": adjudicator.cached_completion_tokens if adjudicator else 0,
                     "estimated_cost_usd_peak_uncached_this_run": round(adjudicator.estimated_actual_usd, 8) if adjudicator else 0,
                     "estimated_cost_usd_peak_uncached_cached_rows": round(adjudicator.cached_estimated_usd, 8) if adjudicator else 0,
                     "estimated_cost_usd_peak_uncached_total_accounted": round(adjudicator.estimated_actual_usd + adjudicator.cached_estimated_usd, 8) if adjudicator else 0,
                     "budget_reserved_usd": round(adjudicator.reserved_usd, 4) if adjudicator else 0,
                     "max_calls": adjudicator.max_calls if adjudicator else 0,
                     "max_budget_usd": adjudicator.max_budget if adjudicator else 0, "model": config.deepseek_model,
                     "cost_method": "API usage tokens × tarifa máxima Flash, suponiendo input sin caché; estimación, no factura."},
        "external_io": {"yapo_requests": 0, "flashproxy_requests": 0, "mongo_writes": 0,
                        "mongo_registry_reads": int(registry_metrics.get("status") == "read_only"),
                        "mongo_publisher_history_reads": int(history_metrics.get("status") == "read_only"),
                        "deepseek_requests": adjudicator.calls if adjudicator else 0},
        "elapsed_seconds": round(time.perf_counter()-started, 3), "human_labels": 0, "precision": None,
        "precision_note": "Sin etiquetas independientes no se afirma precisión ni matriz de confusión.",
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path, records_path = output_dir/"operational_reprocess_summary.json", output_dir/"operational_reprocessed_records.json"
    audit_path = output_dir/"yapo_human_audit.html"
    review_sample_path = output_dir/"human_review_stratified.csv"
    review_sample_counts = _write_stratified_review_sample(rows, review_sample_path)
    report["human_review_sample_path"] = str(review_sample_path)
    report["human_review_sample_size"] = sum(
        review_sample_counts.get(stage, 0)
        for stage in ("1_PUBLISHER_IDENTITY", "2_MULTIPLE_PUBLISHER_ADS", "3_TITLE_DESCRIPTION_RULES")
    )
    report["human_review_sample_strata"] = review_sample_counts
    report["human_review_random_sample_path"] = str(random_review_path)
    report["filter2_audit_json_path"] = f2_audit["json_path"]
    report["filter2_audit_csv_path"] = f2_audit["csv_path"]
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    records_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    _audit_html(rows, audit_path, batch_id)
    report.update(report_path=str(report_path), records_path=str(records_path), human_audit_path=str(audit_path))
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return report


def reclassify_cached_records(input_path: Path, output_dir: Path) -> dict[str, Any]:
    """Refresh rules over a prior HTML extraction without portal, Mongo, or AI I/O."""
    started = time.perf_counter()
    rows = json.loads(input_path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("El JSON de entrada debe ser un arreglo no vacío de fichas extraídas.")
    previous_report_path = input_path.parent / "operational_reprocess_summary.json"
    previous_report = json.loads(previous_report_path.read_text(encoding="utf-8")) if previous_report_path.is_file() else {}
    inputs = [{**(row.get("details") or {}),
               **{key: value for key, value in row.items() if key not in {"details", "classification_previous"}}}
              for row in rows]
    results = classify_operational_batch(inputs, adjudicator=None)
    for row, result in zip(rows, results):
        row["classification"] = result or {"state": "INCIERTO", "reason": "Clasificación pendiente.", "evidence": []}
        row["classification_evidence"] = row["classification"].get("evidence") or []
        row["classification_filter"] = row["classification"].get("classification_filter") or ""
        row["quality_score"] = calculate_quality_score(row).get("quality_score")
        row["quality_score_note"] = "Integridad documental; no es probabilidad de propietario."
    before = dict(Counter(str((row.get("classification_previous") or {}).get("state") or "SIN_CLASIFICAR") for row in rows))
    after = dict(Counter(str((row.get("classification") or {}).get("state") or "SIN_CLASIFICAR") for row in rows))
    transitions = Counter()
    for row in rows:
        old_state = str((row.get("classification_previous") or {}).get("state") or "SIN_CLASIFICAR")
        new_state = str((row.get("classification") or {}).get("state") or "SIN_CLASIFICAR")
        transitions[f"{old_state} -> {new_state}"] += 1
    filters = dict(Counter(str((row.get("classification") or {}).get("classification_filter") or "SIN_FILTRO") for row in rows))
    changed = sum(str((row.get("classification_previous") or {}).get("state") or "") !=
                  str((row.get("classification") or {}).get("state") or "") for row in rows)
    elapsed = round(time.perf_counter() - started, 3)
    output_dir.mkdir(parents=True, exist_ok=True)
    random_review_path = output_dir / "human_review_random_stratified.csv"
    random_review = _write_random_review_sample(rows, random_review_path)
    f2_audit = _write_filter2_audit(rows, output_dir / "filter2_v17_to_v18_audit.json")
    report = {**previous_report,
              "classification_before": before, "classification_after": after,
              "classification_transitions": dict(transitions),
              "classification_changed": changed, "decisive_filters": filters,
              "multiple_ad_metadata_incomplete": sum(bool((row.get("classification") or {}).get("distinct_property_metadata_incomplete")) for row in rows),
              "previous_v17_filter2_audit": f2_audit,
              "human_review_random_sample": random_review,
              "classification_refresh": {"method": "cached_local_extraction; no HTML reread",
                                          "records": len(rows), "elapsed_seconds": elapsed,
                                          "mongo_reads": 0, "mongo_writes": 0,
                                          "yapo_requests": 0, "flashproxy_requests": 0,
                                          "deepseek_requests": 0},
              "elapsed_seconds": round(float(previous_report.get("elapsed_seconds") or 0) + elapsed, 3),
              "human_labels": 0, "precision": None,
              "precision_note": "Sin etiquetas independientes no se afirma precisión ni matriz de confusión."}
    output_dir.joinpath("operational_reprocessed_records.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    _audit_html(rows, output_dir / "yapo_human_audit.html", str(report.get("batch_id") or "yapo-v18"))
    sample_path = output_dir / "human_review_stratified.csv"
    sample_counts = _write_stratified_review_sample(rows, sample_path)
    report["human_review_sample_path"] = str(sample_path)
    report["human_review_sample_size"] = sum(sample_counts.get(stage, 0) for stage in
        ("1_PUBLISHER_IDENTITY", "2_MULTIPLE_PUBLISHER_ADS", "3_TITLE_DESCRIPTION_RULES"))
    report["human_review_sample_strata"] = sample_counts
    report["human_review_random_sample_path"] = str(random_review_path)
    report["filter2_audit_json_path"] = f2_audit["json_path"]
    report["filter2_audit_csv_path"] = f2_audit["csv_path"]
    report["report_path"] = str(output_dir / "operational_reprocess_summary.json")
    report["records_path"] = str(output_dir / "operational_reprocessed_records.json")
    report["human_audit_path"] = str(output_dir / "yapo_human_audit.html")
    (output_dir / "operational_reprocess_summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reprocesa HTML local de Yapo sin peticiones al portal ni escrituras Mongo.")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=LOCAL/"offline_reprocess_20261202")
    parser.add_argument("--batch-id", default=EXPECTED_BATCH)
    parser.add_argument("--enable-deepseek", action="store_true")
    parser.add_argument("--max-ai-calls", type=int, default=0)
    parser.add_argument("--max-ai-budget-usd", type=float, default=0)
    parser.add_argument("--reuse-extracted", action="store_true",
                        help="Reclasifica registros extraídos localmente sin volver a abrir HTML ni conectar a Mongo.")
    args = parser.parse_args(argv)
    if args.reuse_extracted:
        result = reclassify_cached_records(args.input, args.output_dir)
    else:
        result = reprocess_batch(args.input, args.output_dir, batch_id=args.batch_id,
                                 use_deepseek=args.enable_deepseek, max_ai_calls=args.max_ai_calls,
                                 max_ai_budget_usd=args.max_ai_budget_usd)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("html_reparsed") == result.get("scope_active") else 2


if __name__ == "__main__":
    raise SystemExit(main())
