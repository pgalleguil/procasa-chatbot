"""PROCASA operational routing: publisher identity -> ads -> deterministic text.

The secure broker label is an operational exclusion from owner capture, not
a claim of legally verified occupation. Preserve old evidence separately.
"""
from __future__ import annotations
from collections import defaultdict
from pathlib import Path
import os

from .classifier_rules import (
    _confirmed_identity_values, _confirmed_distinct_property,
    _multiple_publisher_ads, _publisher_more_ads_evidence,
    _same_property_candidate, _apply_multiple_ads_policy,
    _classify_yapo_listing_evidence, is_removed_listing, known_broker_brand_in_strong_fields, normalize_text,
)
from .classification_pipeline import get_cached_deepseek_result, store_deepseek_result

VERSION = "yapo-operational-v18.1-distinct-property-identity"
IDENTITY = "1_PUBLISHER_IDENTITY"
MULTIPLE = "2_MULTIPLE_PUBLISHER_ADS"
TEXT = "3_TITLE_DESCRIPTION_RULES"
TERMS = {"propiedades", "inmobiliaria", "inmobiliarias",
         "inmobiliario", "inmobiliarios", "corredor", "corredora", "corredores",
         "corretaje", "broker", "brokers", "realty"}
# Distinctive real-estate markers remain informative when glued to a
# commercial brand (e.g. MarcaPropiedades). Do not use broad substrings
# such as "casa" or "propiedad" inside arbitrary personal names.
COMPOUND_TERMS = {"propiedades", "inmobiliaria", "inmobiliarias",
                  "inmobiliario", "inmobiliarios", "corretaje", "realestate"}
OWNER_CODES = {"OWNER_FIRST_PERSON_EXPLICIT", "OWNER_FIRST_PERSON_POSSESSION"}
BROKER_CODES = {"EXPLICIT_COMMERCIAL_IDENTITY", "COMMISSION_OR_BROKERAGE_FEES", "COMMERCIAL_DESCRIPTION"}
DECISIVE_REGISTRY_MATCH_TYPES = {"EXACT_PROFILE", "EXACT_PROFILE_ID", "EXACT_PHONE"}


def identity_gate(extracted):
    registry = extracted.get("broker_registry_match")
    if (isinstance(registry, dict) and registry.get("available") is True
            and registry.get("matched") is True and not registry.get("conflict")
            and registry.get("entity_type") == "BROKER" and registry.get("active") is True):
        match_type = str(registry.get("match_type") or "").upper()
        if match_type in DECISIVE_REGISTRY_MATCH_TYPES:
            collection = str(registry.get("registry_collection") or "broker_identities")
            ref = str(registry.get("registry_identity_id") or "")
            return {"reason": "Perfil o dato de contacto exacto coincide con corredor registrado en MongoDB.",
                    "evidence": ["broker_registry:" + match_type, "registry_collection:" + collection] + (["registry_identity_id:" + ref] if ref else []),
                    "source": "broker_identity_registry"}
    confirmed = _confirmed_identity_values(extracted)
    if not confirmed:
        return None
    brand = known_broker_brand_in_strong_fields(extracted)
    if brand and brand.get("state") == "CORREDOR_SEGURO":
        return {"reason": "Marca de corretaje conocida en identidad confirmada.",
                "evidence": brand["evidence"], "source": "catalog_match"}
    for field, value in confirmed.items():
        normalized = normalize_text(value)
        tokens = set(normalized.split())
        match = sorted(tokens & TERMS)
        compact = "".join(normalized.split())
        compound = sorted(term for term in COMPOUND_TERMS if term in compact)
        if match or compound or "real estate" in normalized:
            return {"reason": "Nombre del publicador con denominación inmobiliaria.",
                    "evidence": [field + ":" + str(value)], "source": "publisher_commercial_name"}
    return None


def _route_broker(result, source, reason, evidence, stage):
    result.setdefault("underlying_evidence_state", result.get("state"))
    rule = "OPERATIONAL_PUBLISHER_IDENTITY" if stage == IDENTITY else "OPERATIONAL_BROKER_MULTIPLE_ADS"
    if stage == MULTIPLE:
        # This workflow explicitly treats two verified distinct properties
        # attributed to the same exact publisher as CORREDOR_SEGURO. Keep the
        # operational rule transparent without implying legal title proof.
        activity = result.get("property_activity_audit") or {}
        distinct_count = len(activity.get("distinct") or [])
        reason = (
            f"Se observaron al menos {distinct_count + 1} inmuebles distintos "
            "atribuibles al mismo anunciante mediante perfil exacto; según la regla "
            "operativa, se clasifica CORREDOR_SEGURO. Esta etiqueta no acredita "
            "titularidad legal ni identidad registral."
        )
    if rule not in result.get("classification_rule_ids", []):
        result.setdefault("classification_rule_ids", []).append(rule)
    if stage == IDENTITY:
        result.setdefault("broker_evidence", []).extend({"rule_id": rule, "family": "publisher_identity", "field": "publisher", "fragment": item, "strength": "ALTA"} for item in evidence)
        result["evidence_strength"] = "ALTA"
        result["profile_identity_signal"] = True
    result.update(state="CORREDOR_SEGURO", classification_state="CORREDOR_SEGURO",
                  classification_filter=stage, commercial_route="CANJE_POTENCIAL",
                  source=source, reason=reason, classification_reason=reason,
                  confidence=None, confidence_type="operational_policy_not_calibrated_probability",
                  assignment_ready=False, exclude_from_assignment=True,
                  requires_review=bool(result.get("contradictions")),
                  deepseek_required=False, deepseek_call_executed=False,
                  deepseek_status="not_required", classifier_version=VERSION)
    result["evidence"] = list(dict.fromkeys([*(result.get("evidence") or []), *evidence]))
    return result


def multiple_ads_gate(row):
    """Use the same property-level gate in classification and enrichment."""
    from .property_activity import assess_activity
    activity = assess_activity(row)
    distinct = activity["distinct"]
    if not distinct:
        return [], "", activity["unresolved"]
    sources = sorted({source for item in distinct for source in item["sources"]})
    return [str(row["listing_id"]), *[item["listing_id"] for item in distinct]], "+".join(sources), activity["unresolved"]


def classify_operational_batch(records, *, adjudicator=None):
    """Three sequential rules-only gates. The legacy adjudicator is never invoked."""
    # Persisted and checkpoint rows may carry the original seller rail only
    # inside details. Never let a missing/empty flattened field erase it.
    rows = []
    for record in records:
        details = record.get("details")
        row = dict(details) if isinstance(details, dict) else {}
        row.update({k: v for k, v in record.items() if k != "details" and v not in (None, "", [], {})})
        nested_rail = details.get("publisher_more_ads") if isinstance(details, dict) else None
        rail = row.get("publisher_more_ads")
        if isinstance(nested_rail, dict) and (not isinstance(rail, dict) or not rail.get("real_estate_listing_ids")):
            nested_id = str(nested_rail.get("publisher_profile_id") or "")
            row_id = str(row.get("seller_profile_id") or "")
            if nested_id and nested_id == row_id:
                row["publisher_more_ads"] = nested_rail
        rows.append(row)
    details_by_id = {str(row.get("listing_id")): row for row in rows if row.get("listing_id")}
    results = [None] * len(rows)
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        profile = str(row.get("seller_profile_id") or "")
        if profile.isdigit():
            groups[profile].append(i)
    for i, row in enumerate(rows):
        if str(row.get("html_validation_status") or "").upper() in {"BLOCKED", "INVALID", "NOT_CHECKED_AFTER_PORTAL_BLOCK"}:
            continue
        removed = is_removed_listing(row)
        if removed:
            results[i] = removed
            continue
        result = {"evidence": [], "broker_evidence": [], "owner_evidence": [],
                  "contradictions": [], "classification_rule_ids": []}
        results[i] = result
        identity = identity_gate(row)
        if identity:
            _route_broker(result, identity["source"], identity["reason"], identity["evidence"], IDENTITY)
            continue
        from .property_activity import assess_activity
        profile = str(row.get("seller_profile_id") or "")
        activity = assess_activity(row, (rows[j] for j in groups.get(profile, []) if j != i), details_by_id)
        distinct = activity["distinct"]
        ids = [str(row.get("listing_id") or ""), *[item["listing_id"] for item in distinct]] if distinct else []
        source = "+".join(sorted({name for item in distinct for name in item["sources"]}))
        result["distinct_property_metadata_incomplete"] = bool(activity["unresolved"])
        result["property_activity_audit"] = activity
        if ids:
            # Preserve the decisive identifiers so a persisted decision can be audited.
            result["decisive_listing_ids"] = sorted(set(ids))
            result["decisive_ads_source"] = source
            _apply_multiple_ads_policy(result, ids, source)
            _route_broker(result, "operational_multiple_publisher_ads", result["reason"], result.get("evidence") or [], MULTIPLE)
            result["requires_review"] = True
            continue
        from .text_rules import classify_text
        # F3 sees the same adjudicated activity: duplicates are not new
        # properties, unresolved candidates are a veto on owner promotion.
        row = {**row, "property_activity_audit": activity}
        result = classify_text(row)
        registry = row.get("broker_registry_match") or {}
        if (registry.get("available") is True and registry.get("matched") is True
                and registry.get("conflict") is not True
                and str(registry.get("entity_type") or "").upper() == "BROKER"
                and registry.get("active") is True
                and str(registry.get("match_type") or "").upper() not in DECISIVE_REGISTRY_MATCH_TYPES
                and not str(result.get("state") or "").startswith("CORREDOR")):
            # A name match (or a legacy match without its method recorded) is
            # a review candidate, not proof that this Yapo profile is the same
            # person. Only an exact profile or attributed phone can make the
            # registry gate decisive; brand/role text is handled separately.
            match_type = str(registry.get("match_type") or "").upper()
            rule_id = ("REGISTRY_EXACT_NAME_ONLY_REVIEW"
                       if match_type in {"EXACT_NAME", "EXACT_PUBLISHER_NAME"}
                       else "REGISTRY_MATCH_PROVENANCE_REVIEW")
            fragment = ("El nombre coincide con un registro de corredor, pero no hay perfil Yapo ni teléfono exacto que identifique a la misma persona."
                        if rule_id == "REGISTRY_EXACT_NAME_ONLY_REVIEW"
                        else "El registro legado no conserva el método de coincidencia; requiere validar perfil o teléfono antes de usarlo como identidad.")
            candidate = {
                "rule_id": rule_id,
                "field": "broker_registry_match",
                "family": "identity_name_collision_candidate",
                "fragment": fragment,
                "strength": "BAJA",
            }
            result.setdefault("text_weak_evidence", []).append(candidate)
            result.setdefault("classification_rule_ids", []).append(candidate["rule_id"])
            result["requires_review"] = True
            result["assignment_ready"] = False
            result["exclude_from_assignment"] = True
            result["commercial_route"] = "REVISION"
            if result.get("state") == "INCIERTO":
                result["reason"] = result["classification_reason"] = candidate["fragment"]
        result.update(classification_filter=TEXT, classifier_version=VERSION,
                      property_activity_audit=activity,
                      distinct_property_metadata_incomplete=activity["unresolved"])
        from .property_activity import geographic_mismatch
        geo_conflict = geographic_mismatch(row)
        if geo_conflict:
            result["geographic_conflict"] = geo_conflict
            result.setdefault("classification_rule_ids", []).append("LISTING_DESCRIPTION_COMMUNE_MISMATCH")
            result["evidence"] = list(dict.fromkeys([
                *(result.get("evidence") or []),
                "La ubicación explícita de la descripción contradice la comuna publicada.",
            ]))
            result.setdefault("contradictions", []).append({
                "rule_id": "LISTING_DESCRIPTION_COMMUNE_MISMATCH",
                "reason": f"La ficha indica {geo_conflict['listing_commune']} y la descripción ubica el inmueble en {geo_conflict['description_commune_label']}.",
            })
            if str(result.get("state") or "").startswith("DUEÑO"):
                result["state"] = result["classification_state"] = "INCIERTO"
                result["commercial_route"] = "REVISION"
                result["reason"] = result["classification_reason"] = "La ubicación indicada en la descripción contradice la comuna de la ficha; requiere validación humana."
            result["assignment_ready"] = False
            result["exclude_from_assignment"] = True
            result["requires_review"] = True
        results[i] = result
    return results


class TextAdjudicator:
    """Explicitly enabled, bounded API calls; no personal profile fields sent."""
    def __init__(self, config, *, on_update=None):
        self.config = config
        self.on_update = on_update
        self.calls = 0
        self.cache_hits = 0
        self.errors = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.estimated_actual_usd = 0.0
        self.cached_prompt_tokens = 0
        self.cached_completion_tokens = 0
        self.cached_estimated_usd = 0.0
        self.reserved_usd = 0.0
        self.max_calls = max(0, int(config.deepseek_max_calls_per_session))
        self.max_budget = max(0.0, float(config.deepseek_max_budget_usd_per_session))
        local = Path(os.getenv("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "PROCASA" / "Yapo"
        self.cache_path = local / "llm_cache" / "operational_v11.jsonl"

    def _notify(self):
        if self.on_update:
            self.on_update({
                "stage": "classification", "deepseek_calls": self.calls,
                "deepseek_cache_hits": self.cache_hits, "deepseek_errors": self.errors,
                "deepseek_prompt_tokens": self.prompt_tokens,
                "deepseek_completion_tokens": self.completion_tokens,
                "deepseek_cached_prompt_tokens": self.cached_prompt_tokens,
                "deepseek_cached_completion_tokens": self.cached_completion_tokens,
                "deepseek_actual_cost_usd": round(self.estimated_actual_usd + self.cached_estimated_usd, 8),
                "deepseek_new_cost_usd": round(self.estimated_actual_usd, 8),
                "deepseek_cached_cost_usd": round(self.cached_estimated_usd, 8),
                "deepseek_reserved_usd": round(self.reserved_usd, 4),
                "deepseek_max_calls": self.max_calls,
                "deepseek_max_budget_usd": self.max_budget,
            })

    @staticmethod
    def _peak_uncached_cost(usage):
        # Official DeepSeek Flash peak list rates: $0.30/M input and $1.20/M output.
        # Treating every prompt token as a cache miss gives a conservative estimate.
        try:
            input_tokens = max(0, int(usage.get("prompt_tokens") or 0))
            output_tokens = max(0, int(usage.get("completion_tokens") or 0))
        except (TypeError, ValueError):
            return 0, 0, 0.0
        cost = (input_tokens * 0.30 + output_tokens * 1.20) / 1_000_000
        return input_tokens, output_tokens, cost

    def __call__(self, row):
        from owner_evidence_deepseek import adjudicate_owner_evidence
        text = {"listing_id": row.get("listing_id"), "title": row.get("title") or "",
                "description": row.get("description") or row.get("descripcion") or "",
                "seller_type": VERSION}
        # Versioned cache namespace; only text and listing ID in fingerprint.
        cached = get_cached_deepseek_result(text, path=self.cache_path)
        if cached and (cached.get("result") or {}).get("status") == "VALID":
            self.cache_hits += 1
            self.cached_prompt_tokens += max(0, int(cached.get("input_tokens") or 0))
            self.cached_completion_tokens += max(0, int(cached.get("output_tokens") or 0))
            self.cached_estimated_usd += max(0.0, float(cached.get("estimated_cost_usd") or 0))
            self._notify()
            return {**cached["result"], "cached": True, "executed": False}
        if not self.config.deepseek_api_key or not text["description"]:
            return {"status": "PENDING_IA", "executed": False}
        # Explicit conservative reservation per request; estimate, not a provider invoice.
        reservation = 0.02
        if self.calls >= self.max_calls or self.reserved_usd + reservation > self.max_budget:
            return {"status": "BUDGET_EXHAUSTED", "executed": False}
        self.calls += 1
        self.reserved_usd += reservation
        try:
            answer = adjudicate_owner_evidence(
                {"title": text["title"], "description": text["description"]},
                api_key=self.config.deepseek_api_key, base_url=self.config.deepseek_base_url,
                model=self.config.deepseek_model, timeout=self.config.deepseek_timeout_seconds,
                max_tokens=min(900, max(100, int(self.config.deepseek_max_tokens))), max_attempts=1)
        except Exception:
            self.errors += 1
            self._notify()
            return {"status": "ERROR", "executed": True}
        result = {"status": answer.status, "evidence": answer.evidence}
        usage = answer.raw.get("usage") or {}
        input_tokens, output_tokens, actual_cost = self._peak_uncached_cost(usage)
        self.prompt_tokens += input_tokens
        self.completion_tokens += output_tokens
        self.estimated_actual_usd += actual_cost
        if answer.status != "VALID":
            self.errors += int(answer.status == "ERROR")
        if answer.status == "VALID":
            try:
                store_deepseek_result(text, result, input_tokens=usage.get("prompt_tokens") or 0,
                                      output_tokens=usage.get("completion_tokens") or 0,
                                      estimated_cost_usd=actual_cost, path=self.cache_path)
            except OSError:
                result["cache_write_failed"] = True
        self._notify()
        return {**result, "executed": True}
