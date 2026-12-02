"""Publication date evidence; never substitute scraping or modification date."""
from __future__ import annotations

from datetime import date
import re
import unicodedata
from typing import Any


def _fold(value: str) -> str:
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()


_MONTHS = {
    name: index for index, name in enumerate(
        ("enero", "febrero", "marzo", "abril", "mayo", "junio",
         "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"), 1
    )
}
_MONTHS["setiembre"] = 9


def _exact_date(raw: str) -> str:
    text = _fold(raw.strip())
    patterns = (
        (r"\b(\d{4})-(\d{2})-(\d{2})(?:[tT ][0-9:]+(?:[zZ]|[+-]\d{2}:?\d{2})?)?\b", "iso"),
        (r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b", "local"),
        (r"\b(\d{1,2})\s+(?:de\s+)?([a-z]+)\s+(?:de\s+)?(\d{4})\b", "month"),
    )
    for pattern, kind in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        a, b, c = match.groups()
        try:
            if kind == "iso":
                value = date(int(a), int(b), int(c))
            elif kind == "local":
                value = date(int(c), int(b), int(a))
            else:
                value = date(int(c), _MONTHS[b], int(a))
        except (ValueError, KeyError):
            continue
        if value <= date.today():
            return value.isoformat()
    return ""


def _normalize_date_candidates(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    evidence = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("raw") or "").strip()
        source = str(item.get("source") or "").strip()
        if not raw or not source:
            continue
        normalized = _exact_date(raw)
        entry = {"raw": raw, "source": source, "normalized": normalized}
        if entry not in evidence:
            evidence.append(entry)
    dates = {item["normalized"] for item in evidence if item["normalized"]}
    chosen = next((item for item in evidence if item["normalized"]), evidence[0] if evidence else {})
    return {
        "value": next(iter(dates)) if len(dates) == 1 else "",
        "raw": chosen.get("raw", ""),
        "source": chosen.get("source", ""),
        "status": "CONFLICTO" if len(dates) > 1 else "EXACTA" if dates else (
            "NO_NORMALIZABLE" if evidence else "NO_DISPONIBLE"
        ),
        "evidence": evidence,
    }


def normalize_publication_date(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    value = _normalize_date_candidates(candidates)
    return {
        "fecha_publicacion": value["value"],
        "fecha_publicacion_raw": value["raw"],
        "fecha_publicacion_source": value["source"],
        "fecha_publicacion_status": value["status"],
        "fecha_publicacion_evidence": value["evidence"],
    }


def normalize_update_date(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """Normalize modification dates separately; never use them as publication dates."""
    value = _normalize_date_candidates(candidates)
    return {
        "fecha_actualizacion": value["value"],
        "fecha_actualizacion_raw": value["raw"],
        "fecha_actualizacion_source": value["source"],
        "fecha_actualizacion_status": value["status"],
        "fecha_actualizacion_evidence": value["evidence"],
    }


def publication_candidates(soup: Any, product: dict[str, Any]) -> list[dict[str, str]]:
    """Read explicit listing metadata and narrowly scoped publication labels."""
    candidates: list[dict[str, str]] = []
    def add(raw: Any, source: str) -> None:
        if isinstance(raw, str) and raw.strip():
            candidates.append({"raw": raw.strip(), "source": source})
    for key in ("datePosted", "datePublished"):
        add(product.get(key), "listing_jsonld:" + key)
    offers = product.get("offers")
    if isinstance(offers, dict):
        for key in ("datePosted", "datePublished"):
            add(offers.get(key), "listing_jsonld:offers:" + key)
    for node in soup.select('meta[property="article:published_time"], meta[itemprop="datePosted"], meta[itemprop="datePublished"], time[itemprop="datePosted"], time[itemprop="datePublished"]'):
        add(node.get("content") or node.get("datetime") or node.get_text(" ", strip=True), "explicit_publication_metadata")
    # Labels must identify publication, not an arbitrary date in description.
    for node in soup.find_all(["span", "p", "time", "dt"]):
        value = node.get_text(" ", strip=True)
        if not value or len(value) > 110:
            continue
        match = re.match(r"^(?:publicad[oa](?:\s+el)?|fecha\s+de\s+publicaci[oó]n)\s*[:\-]?\s*(.*)$", value, re.I)
        if not match:
            continue
        if match.group(1).strip():
            add(node.get("datetime") or match.group(1), "explicit_publication_label")
        elif node.name == "dt":
            sibling = node.find_next_sibling("dd")
            if sibling:
                add(sibling.get_text(" ", strip=True), "explicit_publication_label_pair")
        else:
            sibling = node.find_next_sibling()
            if sibling and sibling.name in {"time", "span", "p"}:
                raw = sibling.get("datetime") or sibling.get_text(" ", strip=True)
                if _exact_date(raw):
                    add(raw, "explicit_publication_label_pair")
    return candidates


def update_candidates(soup: Any, product: dict[str, Any]) -> list[dict[str, str]]:
    """Read only explicit update metadata/labels, never publication labels."""
    candidates: list[dict[str, str]] = []

    def add(raw: Any, source: str) -> None:
        if isinstance(raw, str) and raw.strip():
            candidates.append({"raw": raw.strip(), "source": source})

    for key in ("dateModified", "dateUpdated"):
        add(product.get(key), "listing_jsonld:" + key)
    offers = product.get("offers")
    if isinstance(offers, dict):
        for key in ("dateModified", "dateUpdated"):
            add(offers.get(key), "listing_jsonld:offers:" + key)
    for node in soup.select(
        'meta[property="article:modified_time"], meta[property="og:updated_time"], '
        'meta[itemprop="dateModified"], meta[itemprop="dateUpdated"], '
        'time[itemprop="dateModified"], time[itemprop="dateUpdated"]'
    ):
        add(node.get("content") or node.get("datetime") or node.get_text(" ", strip=True), "explicit_update_metadata")
    label_re = re.compile(
        r"^(?:actualizad[oa](?:\s+el)?|fecha\s+de\s+actualizaci[oó]n|[uú]ltima\s+actualizaci[oó]n)\s*[:\-]?\s*(.*)$",
        re.I,
    )
    for node in soup.find_all(["span", "p", "time", "dt"]):
        text = node.get_text(" ", strip=True)
        if not text or len(text) > 110:
            continue
        match = label_re.match(text)
        if not match:
            continue
        if match.group(1).strip():
            add(node.get("datetime") or match.group(1), "explicit_update_label")
        elif node.name == "dt":
            sibling = node.find_next_sibling("dd")
            if sibling:
                add(sibling.get_text(" ", strip=True), "explicit_update_label_pair")
        else:
            sibling = node.find_next_sibling()
            if sibling and sibling.name in {"time", "span", "p"}:
                add(sibling.get("datetime") or sibling.get_text(" ", strip=True), "explicit_update_label_pair")
    return candidates
