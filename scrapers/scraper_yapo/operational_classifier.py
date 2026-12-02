"""PROCASA operational routing: publisher identity -> ads -> text/IA.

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

VERSION = "yapo-operational-v12-registry-and-ads"
IDENTITY = "1_PUBLISHER_IDENTITY"
MULTIPLE = "2_MULTIPLE_PUBLISHER_ADS"
TEXT = "3_TITLE_DESCRIPTION_IA"
TERMS = {"propiedad", "propiedades", "inmobiliaria", "inmobiliarias",
         "inmobiliario", "inmobiliarios", "corredor", "corredora", "corredores",
         "corretaje", "broker", "brokers", "casa", "casas", "realty"}
# Distinctive real-estate markers remain informative when glued to a
# commercial brand (e.g. MarcaPropiedades). Do not use broad substrings
# such as "casa" or "propiedad" inside arbitrary personal names.
COMPOUND_TERMS = {"propiedades", "inmobiliaria", "inmobiliarias",
                  "inmobiliario", "inmobiliarios", "corretaje", "realestate"}
OWNER_CODES = {"OWNER_FIRST_PERSON_EXPLICIT", "OWNER_FIRST_PERSON_POSSESSION"}
BROKER_CODES = {"EXPLICIT_COMMERCIAL_IDENTITY", "COMMISSION_OR_BROKERAGE_FEES", "COMMERCIAL_DESCRIPTION"}


def identity_gate(extracted):
    registry = extracted.get("broker_registry_match")
    if (isinstance(registry, dict) and registry.get("available") is True
            and registry.get("matched") is True and not registry.get("conflict")
            and registry.get("entity_type") == "BROKER" and registry.get("active") is True):
        match_type = str(registry.get("match_type") or "EXACT_REGISTRY_KEY")
        collection = str(registry.get("registry_collection") or "broker_identities")
        ref = str(registry.get("registry_identity_id") or "")
        return {"reason": "Identidad coincidente con corredor registrado en MongoDB.",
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
    """Use only attributable real-estate IDs; reject explicit duplicates.

    Reusable by the profile-enrichment scheduler to avoid needless requests.
    """
    metadata_incomplete = False
    ids, source = _multiple_publisher_ads(row)
    if not ids:
        # The seller-specific rail is an attributed inventory of ads. A
        # verified distinct ID suffices for our commercial rule, except
        # demonstrable republications. Missing card data is disclosed.
        rail = row.get("publisher_more_ads") or {}
        ev = _publisher_more_ads_evidence(row)
        current = str(row.get("listing_id") or "")
        if ev and current.isdigit():
            by_id = {str(card.get("listing_id")): card for card in rail.get("real_estate_listing_cards") or [] if isinstance(card, dict)}
            others = sorted(set(str(v) for v in rail.get("real_estate_listing_ids") or []) & set(ev[0]["listing_ids"]))
            others = [v for v in others if v.isdigit() and v != current and not _same_property_candidate(row, by_id.get(v, {}))]
            if others:
                ids, source = [current, *others], "attributed_seller_rail_distinct_ad_ids"
                metadata_incomplete = any(not _confirmed_distinct_property(row, by_id.get(v, {})) for v in others)
    return ids, source, metadata_incomplete


def classify_operational_batch(records, *, adjudicator=None):
    """Only unresolved, verified text records reach the optional IA adjudicator."""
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
        ids, source, incomplete_metadata = multiple_ads_gate(row)
        if incomplete_metadata:
            result["distinct_property_metadata_incomplete"] = True
        if not ids:
            profile = str(row.get("seller_profile_id") or "")
            current = str(row.get("listing_id") or "")
            other_ids = {str(rows[j].get("listing_id") or "") for j in groups.get(profile, [])
                         if j != i and not is_removed_listing(rows[j])
                         and str(rows[j].get("html_validation_status") or "").upper() not in {"BLOCKED", "INVALID", "NOT_CHECKED_AFTER_PORTAL_BLOCK"}
                         and _confirmed_distinct_property(row, rows[j])}
            other_ids = {v for v in other_ids if v.isdigit() and v != current}
            if current.isdigit() and other_ids:
                ids, source = [current, *sorted(other_ids)], "exact_profile_current_batch"
        if ids:
            # Preserve the decisive identifiers so a persisted decision can be audited.
            result["decisive_listing_ids"] = sorted(set(ids))
            result["decisive_ads_source"] = source
            _apply_multiple_ads_policy(result, ids, source)
            _route_broker(result, "operational_multiple_publisher_ads", result["reason"], result.get("evidence") or [], MULTIPLE)
            result["requires_review"] = True
            continue
        result = _classify_yapo_listing_evidence(row) or result
        results[i] = result
        result.update(classification_filter=TEXT, classifier_version=VERSION,
                      deepseek_required=True, deepseek_call_executed=False,
                      deepseek_status="PENDING_IA", assignment_ready=False,
                      exclude_from_assignment=True, requires_review=True)
        old_state = result.get("state")
        result["pre_ia_state"] = old_state
        # No false owner confirmation if IA is disabled or unavailable.
        result.update(state="INCIERTO", classification_state="INCIERTO", commercial_route="REVISION",
                      reason="Sin decisión final: requiere análisis IA de título y descripción.",
                      classification_reason="Sin decisión final: requiere análisis IA de título y descripción.")
        if adjudicator is None or row.get("filter_status") in {"FUERA_DE_FILTRO", "PENDIENTE_VALIDACION"}:
            continue
        answer = adjudicator(row)
        result.update(deepseek_status=answer.get("status", "ERROR"),
                      deepseek_call_executed=bool(answer.get("executed")),
                      deepseek_cache_hit=bool(answer.get("cached")))
        if answer.get("status") != "VALID":
            continue
        evidence = [v for v in answer.get("evidence", []) if isinstance(v, dict) and v.get("source_field") in {"title", "description"}]
        result["deepseek_structured_evidence"] = evidence
        codes = {v.get("code") for v in evidence}
        # A confirmed broker identity never reaches this stage. Text signals
        # may still show brokerage, but an unsupported label cannot promote ownership.
        if codes & BROKER_CODES:
            state = "CORREDOR_PROBABLE"
        elif codes & OWNER_CODES and old_state == "DUEÑO_PROBABLE" and not result.get("contradictions"):
            state = "DUEÑO_PROBABLE"
        else:
            state = "INCIERTO"
        reason = "Análisis IA de texto con citas verificadas; no acredita titularidad legal."
        result.update(state=state, classification_state=state, reason=reason,
                      classification_reason=reason, deepseek_required=False,
                      commercial_route="CANJE_POTENCIAL" if state.startswith("CORREDOR") else "CAPTACION_POTENCIAL" if state.startswith("DUEÑO") else "REVISION")
        result["evidence"] = list(dict.fromkeys([*(result.get("evidence") or []), *(str(v.get("quote")) for v in evidence if v.get("quote"))]))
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
