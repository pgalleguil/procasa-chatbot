"""Benchmark A/B/C/D retrieval architectures on one labeled local snapshot.

This tool never contacts listing portals, MongoDB, or external model APIs. It
requires human judgments collected from actual property records and photos.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import importlib
import json
import math
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from chatbot.local_property_multimodal import (  # noqa: E402
    LocalPropertyMediaStore, SQLiteVisualRetriever, evaluate_rankings,
)
from chatbot.local_property_search import LocalPropertyIndex, filter_property  # noqa: E402
from scripts.local_property_search_app import DesktopEngine, result_rows  # noqa: E402

BGE_M3_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
BGE_RERANKER_REVISION = "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"
DEFAULT_QUERIES = ROOT / "benchmarks" / "procasa_multimodal_queries_v2.json"


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return round(ordered[index], 3)


def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _judgments(path, queries):
    raw = _load_json(path)
    items = raw.get("queries") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError("judgments JSON needs a non-empty 'queries' list")
    corpus = {item["id"]: item for item in queries}
    output = {}
    for item in items:
        query_id = str(item.get("query_id") or "")
        if query_id not in corpus or query_id in output:
            raise ValueError(f"unknown or duplicate judged query: {query_id}")
        profile, relevance = item.get("profile"), item.get("relevance")
        if not isinstance(profile, dict) or not isinstance(relevance, dict) or not relevance:
            raise ValueError(f"{query_id} needs a manually checked profile and relevance labels")
        if any(not isinstance(key, str) or not key for key in relevance):
            raise ValueError(f"{query_id} contains an invalid listing key")
        if any(isinstance(grade, bool) or grade not in (0, 1, 2, 3) for grade in relevance.values()):
            raise ValueError(f"{query_id} relevance grades must be 0..3")
        profile = deepcopy(profile)
        profile["query"] = corpus[query_id]["query"]
        output[query_id] = {"profile": profile, "relevance": relevance}
    return output


def _provider(factory_spec, model_dir, device):
    if not factory_spec or not model_dir:
        return None
    checkpoint = Path(model_dir).resolve()
    if not checkpoint.is_dir():
        raise ValueError("visual model directory must exist locally; this tool never downloads one")
    module_name, separator, factory_name = factory_spec.partition(":")
    if not separator or not module_name or not factory_name:
        raise ValueError("visual provider factory must use module:callable syntax")
    module = importlib.import_module(module_name)
    factory = getattr(module, factory_name, None)
    if not callable(factory):
        raise ValueError("visual provider factory is not callable")
    provider = factory(model_dir=checkpoint, device=device, local_files_only=True)
    if not str(getattr(provider, "model_revision", "")).strip():
        raise ValueError("visual provider must report an immutable local model_revision")
    return provider


def _memory_snapshot(device):
    result = {"ram_mb": None, "cuda_allocated_mb": None, "cuda_reserved_mb": None}
    try:
        import psutil
        result["ram_mb"] = round(psutil.Process().memory_info().rss / 1024**2, 1)
    except Exception:
        pass
    try:
        import torch
        if device == "cuda" and torch.cuda.is_available():
            result["cuda_allocated_mb"] = round(torch.cuda.memory_allocated() / 1024**2, 1)
            result["cuda_reserved_mb"] = round(torch.cuda.memory_reserved() / 1024**2, 1)
    except Exception:
        pass
    return result


def _run_variant(engine, variant, profiles, labels, splits, *, visual_retriever=None):
    use_captions = variant in {"B", "D"}
    index = LocalPropertyIndex(engine.index.rows, engine.embedder, cache=engine.cache,
                               reranker=engine.reranker, rerank_pool=engine.args.rerank_pool,
                               visual_retriever=visual_retriever, visual_text=use_captions)
    rankings, latencies, candidate_counts, violations = {}, [], {}, 0
    for query_id, profile in profiles.items():
        started = time.perf_counter()
        result = index.search(profile, limit=min(500, max(100, len(engine.index.rows))),
                              now=datetime.now(timezone.utc))
        latencies.append((time.perf_counter() - started) * 1000)
        ranked_rows = result_rows(result, engine.rows)
        ranked_keys = [item["listing_key"] for item in ranked_rows]
        for listing_key in ranked_keys:
            state, _reasons = filter_property(profile, engine.rows[listing_key], datetime.now(timezone.utc))
            violations += state == "excluded"
        rankings[query_id] = ranked_keys
        candidate_counts[query_id] = {"compatible": result["compatible_count"],
                                      "review": result["review_count"],
                                      "returned": len(ranked_keys), "truncated": len(ranked_keys) >= 500}
    if violations:
        raise AssertionError(f"{variant} returned {violations} candidates that fail mandatory filters")
    reports = {}
    for split in ("development", "evaluation"):
        query_ids = [query_id for query_id in profiles if splits[query_id] == split]
        labeled = [query_id for query_id in query_ids if query_id in labels]
        if not labeled:
            reports[split] = {"status": "NOT_EVALUATED_NO_HUMAN_LABELS", "queries_in_corpus": len(query_ids)}
            continue
        reports[split] = {"status": "EVALUATED", **evaluate_rankings(
            {key: rankings[key] for key in labeled},
            {key: labels[key] for key in labeled})}
        visual_ids = [query_id for query_id in labeled
                      if "visual" in str(splits.get(query_id + ":category", ""))]
        if visual_ids:
            reports[split]["visual_subset"] = evaluate_rankings(
                {key: rankings[key] for key in visual_ids},
                {key: labels[key] for key in visual_ids})
    return {"variant": variant, "captions_in_text": use_captions,
            "direct_visual_retrieval": visual_retriever is not None,
            "mandatory_filter_violations": violations,
            "latency_ms": {"mean": round(statistics.mean(latencies), 3) if latencies else None,
                           "p50": _percentile(latencies, .50), "p95": _percentile(latencies, .95)},
            "candidate_counts": candidate_counts, "metrics": reports,
            "memory_after_run": _memory_snapshot(engine.args.device)}


def benchmark(args):
    corpus = _load_json(args.queries)
    query_items = corpus.get("queries") if isinstance(corpus, dict) else None
    if not isinstance(query_items, list) or len(query_items) < 50:
        raise ValueError("query corpus must contain at least 50 authored cases")
    if len({item.get("id") for item in query_items}) != len(query_items):
        raise ValueError("query corpus contains duplicate IDs")
    if any(item.get("split") not in {"development", "evaluation"} for item in query_items):
        raise ValueError("each query must be assigned to development or evaluation before judging")
    judged = _judgments(args.judgments, query_items)
    engine_args = argparse.Namespace(
        catalog=Path(args.catalog).resolve(), cache=Path(args.cache).resolve(),
        model=args.model, revision=args.revision, reranker=args.reranker,
        reranker_revision=args.reranker_revision, device=args.device,
        allow_model_download=False, batch_size=args.batch_size,
        reranker_batch_size=args.reranker_batch_size, rerank_pool=args.rerank_pool,
        operational_search=True, demand_path=args.demand_path,
        procasa_source_max_age_days=args.source_max_age_days, uf_conversion=None,
    )
    engine = DesktopEngine(engine_args)
    model_started = time.perf_counter()
    engine.reload()
    model_load_seconds = round(time.perf_counter() - model_started, 3)
    if engine.embedder is None or engine.reranker is None:
        raise RuntimeError("BGE-M3 and BGE-reranker-v2-m3 were not both loaded from local/model cache")
    visual_provider = _provider(args.visual_provider_factory, args.visual_model_dir, args.device)
    visual_retriever = None
    visual_unavailable_reason = None
    media_stats = {"configured": False}
    if visual_provider:
        store = LocalPropertyMediaStore(engine_args.catalog)
        media_stats = store.stats()
        namespace = str(getattr(visual_provider, "visual_embedding_namespace",
                                getattr(visual_provider, "model_revision", ""))).strip()
        with store.connect() as db:
            embedding_rows = db.execute("SELECT COUNT(*) FROM procasa_image_embeddings WHERE namespace=?",
                                        (namespace,)).fetchone()[0]
        if embedding_rows:
            visual_retriever = SQLiteVisualRetriever(store, visual_provider, namespace)
        else:
            visual_unavailable_reason = "NO_CURRENT_VISUAL_EMBEDDINGS_IN_LOCAL_CATALOG"
    else:
        visual_unavailable_reason = "NO_CONFIGURED_LOCAL_VISION_ENCODER"

    profiles, labels, splits = {}, {}, {}
    category_by_id = {}
    for item in query_items:
        query_id = item["id"]
        if query_id not in judged:
            continue
        profiles[query_id] = judged[query_id]["profile"]
        labels[query_id] = judged[query_id]["relevance"]
        splits[query_id] = item["split"]
        category_by_id[query_id] = item.get("category", "")
    if not profiles:
        raise ValueError("no corpus queries have manual profiles and actual-property relevance labels")
    # Keep query categories separate for visual-subset reporting.
    for query_id in profiles:
        splits[query_id + ":category"] = category_by_id[query_id]

    variants = []
    for variant in ("A", "B"):
        variants.append(_run_variant(engine, variant, profiles, labels, splits))
    if visual_retriever:
        for variant in ("C", "D"):
            variants.append(_run_variant(engine, variant, profiles, labels, splits,
                                         visual_retriever=visual_retriever))
    else:
        variants.extend({"variant": variant, "status": "NOT_RUN", "reason": visual_unavailable_reason,
                         "direct_visual_retrieval": True} for variant in ("C", "D"))
    result = {"benchmark": "PROCASA local multimodal architecture comparison",
              "generated_at_utc": datetime.now(timezone.utc).isoformat(),
              "catalog_path": str(engine_args.catalog), "catalog_signature": engine.signature,
              "catalog_rows": len(engine.rows), "model_ids": {"text_encoder": args.model,
                  "text_revision": args.revision, "reranker": args.reranker,
                  "reranker_revision": args.reranker_revision},
              "model_load_seconds": model_load_seconds,
              "query_corpus": {"path": str(Path(args.queries).resolve()),
                  "count": len(query_items), "authored_synthetic": True,
                  "development": sum(item["split"] == "development" for item in query_items),
                  "evaluation": sum(item["split"] == "evaluation" for item in query_items)},
              "judgments": {"path": str(Path(args.judgments).resolve()),
                  "human_labeled_queries": len(labels),
                  "human_labeled_candidates": sum(len(value) for value in labels.values()),
                  "coverage_of_catalog_rows": round(len({listing_key for value in labels.values()
                                                           for listing_key in value}) / max(1, len(engine.rows)), 6),
                  "method": "Actual property records/photos manually reviewed; model output is not ground truth."},
              "multimedia_coverage": media_stats,
              "visual_provider": str(getattr(visual_provider, "model_revision", "NOT_CONFIGURED")),
              "visual_unavailable_reason": visual_unavailable_reason,
              "external_api_calls": 0, "portal_requests": 0, "mongo_requests": 0,
              "variants": variants,
              "limits": ["Do not tune weights against evaluation split.",
                         "Metrics describe only the manually judged candidate universe.",
                         "A/B use the exact BGE-M3 and reranker revisions above."]}
    output_path = Path(args.output).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, help="catalog_operativo.db local SQLite snapshot")
    parser.add_argument("--cache", required=True, help="existing BGE-M3 embedding cache SQLite")
    parser.add_argument("--judgments", required=True, help="JSON with manually checked profiles/relevance labels")
    parser.add_argument("--queries", default=DEFAULT_QUERIES)
    parser.add_argument("--output", default="multimodal_benchmark_results.json")
    parser.add_argument("--demand-path")
    parser.add_argument("--source-max-age-days", type=int, default=180)
    parser.add_argument("--model", default="BAAI/bge-m3")
    parser.add_argument("--revision", default=BGE_M3_REVISION)
    parser.add_argument("--reranker", default="BAAI/bge-reranker-v2-m3")
    parser.add_argument("--reranker-revision", default=BGE_RERANKER_REVISION)
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--reranker-batch-size", type=int, default=4)
    parser.add_argument("--rerank-pool", type=int, default=50)
    parser.add_argument("--visual-model-dir")
    parser.add_argument("--visual-provider-factory", help="Trusted local module:factory adapter; never a remote API")
    args = parser.parse_args()
    try:
        result = benchmark(args)
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps({"output": str(Path(args.output).resolve()),
                      "human_labeled_queries": result["judgments"]["human_labeled_queries"],
                      "variants": [{"variant": item["variant"], "status": item.get("status", "EVALUATED")}
                                   for item in result["variants"]]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
