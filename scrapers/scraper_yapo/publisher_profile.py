"""Bounded, seller-profile-ID based Yapo history collection through FlashProxy only."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from html import unescape
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

try:
    from .downloader import DownloadResult, download_html
    from .proxy_manager import ProxyManager
except ImportError:  # direct script execution
    from downloader import DownloadResult, download_html
    from proxy_manager import ProxyManager

_DETAIL_LINK_RE = re.compile(r"/bienes-raices-(?:venta|alquiler)-[^/?#]+/(?:[^/?#]+/)?(\d{6,})(?:[/?#]|$)", re.I)
_RELATED_RE = re.compile(r"related|recomend|similar|sugerid|carousel|sponsored", re.I)
_CARD_RE = re.compile(r"ad|tile|listing|card|publication|publicacion", re.I)
_PROFILE_PATH_RE = re.compile(r"^/user/profile/id/(\d{5,})/?$")
_COMMERCIAL_CUE_RE = re.compile(r"\b(?:corretaje|corredor(?:a)?|inmobiliaria|honorarios|comision(?:es)?)\b", re.I)
_OWNER_CUE_PATTERNS = {
    "OWNER_ROLE_SELF": re.compile(r"\b(?:soy|somos)\s+(?:el\s+|la\s+)?(?:dueñ[oa]s?|propietari[oa]s?)\b", re.I),
    "OWNER_DIRECT_SALE": re.compile(r"\b(?:dueñ[oa]s?|propietari[oa]s?)\s+direct[oa]s?\b", re.I),
    "OWNER_FIRST_PERSON_SALE": re.compile(r"\b(?:vendo|vendemos)\s+(?:mi|nuestra|nuestro)\s+(?:propiedad|casa|departamento|depto|vivienda|inmueble)\b", re.I),
}


def _normalized_listing_title(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _exact_duplicate_profile_cards(listings: list[dict[str, Any]]) -> list[list[str]]:
    """Conservatively flag same-title cards for one location/type/operation."""
    grouped: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
    for item in listings:
        title = _normalized_listing_title(str(item.get("title") or ""))
        comuna = _normalized_listing_title(str(item.get("comuna") or ""))
        listing_id = str(item.get("listing_id") or "").strip()
        if not title or not comuna or not listing_id:
            continue
        key = (
            title, comuna,
            str(item.get("operation") or "").casefold(),
            str(item.get("property_type") or "").casefold(),
        )
        grouped[key].append(listing_id)
    return [sorted(ids) for ids in grouped.values() if len(set(ids)) > 1]


def _profile_url(profile_id: str, candidate_url: str = "") -> str:
    candidate = urljoin("https://www.yapo.cl/", candidate_url or f"/user/profile/id/{profile_id}")
    parsed = urlparse(candidate)
    match = _PROFILE_PATH_RE.fullmatch(parsed.path)
    if parsed.scheme != "https" or parsed.hostname not in {"www.yapo.cl", "yapo.cl"}:
        raise ValueError("seller_profile_url must be an HTTPS Yapo profile URL")
    if not match or match.group(1) != str(profile_id):
        raise ValueError("seller_profile_url does not match seller_profile_id")
    return candidate


def _primary_root(soup: BeautifulSoup):
    root = soup.find("main") or soup.select_one('[data-testid*="profile"]') or soup.body or soup
    for node in list(root.find_all(True)):
        if node.attrs is None:  # an earlier related container may have decomposed this node
            continue
        attrs = " ".join((
            str(node.get("id") or ""),
            " ".join(str(value) for value in (node.get("class") or [])),
            str(node.get("data-testid") or ""),
        ))
        if node is not root and _RELATED_RE.search(attrs):
            node.decompose()
    return root


def _card_for_anchor(anchor, root):
    node = anchor
    for _ in range(6):
        if node is None or node is root:
            break
        attrs = " ".join((
            str(node.get("id") or ""),
            " ".join(str(value) for value in (node.get("class") or [])),
            str(node.get("data-testid") or ""),
        ))
        if node.name in {"article", "li"} or _CARD_RE.search(attrs):
            return node
        node = node.parent
    return anchor.parent or anchor


def _operation_and_type(url: str) -> tuple[str, str]:
    path = urlparse(url).path.lower()
    operation = "arriendo" if "alquiler" in path else "venta" if "venta" in path else "desconocido"
    category = path.split("bienes-raices-", 1)[-1].split("/", 1)[0]
    property_type = next((
        label for token, label in (
            ("casas", "casa"), ("departamentos", "departamento"),
            ("terrenos", "terreno"), ("parcelas", "parcela"),
            ("oficinas", "oficina"), ("locales", "local"),
        ) if token in category
    ), "desconocido")
    return operation, property_type


def parse_publisher_profile_page(
    source: str,
    *,
    seller_profile_id: str,
    profile_url: str,
) -> dict[str, Any]:
    """Parse only listing links in the profile's primary content, never recommendations."""
    canonical_profile_url = _profile_url(seller_profile_id, profile_url)
    soup = BeautifulSoup(source or "", "html.parser")
    root = _primary_root(soup)
    listing_by_id: dict[str, dict[str, Any]] = {}
    for anchor in root.find_all("a", href=True):
        href = urljoin(canonical_profile_url, str(anchor.get("href") or ""))
        parsed = urlparse(href)
        match = _DETAIL_LINK_RE.search(parsed.path)
        if parsed.scheme != "https" or parsed.hostname not in {"www.yapo.cl", "yapo.cl"} or not match:
            continue
        listing_id = match.group(1)
        card = _card_for_anchor(anchor, root)
        card_text = " ".join(unescape(card.get_text(" ", strip=True)).split())
        title = " ".join(anchor.get_text(" ", strip=True).split()) or str(anchor.get("title") or "")
        if not title:
            heading = card.find(["h2", "h3", "h4"])
            if heading:
                title = " ".join(heading.get_text(" ", strip=True).split())
        location = ""
        for node in card.find_all(True):
            attrs = " ".join((
                str(node.get("id") or ""),
                " ".join(str(value) for value in (node.get("class") or [])),
                str(node.get("data-testid") or ""),
            ))
            if re.search(r"location|comuna|district", attrs, re.I):
                location = " ".join(node.get_text(" ", strip=True).split())
                if location:
                    break
        operation, property_type = _operation_and_type(href)
        owner_cues = sorted(
            cue for cue, pattern in _OWNER_CUE_PATTERNS.items()
            if pattern.search(card_text)
        )
        item = {
            "listing_id": listing_id,
            "url": href.split("#", 1)[0],
            "title": title,
            "card_text": card_text,
            "comuna": location,
            "operation": operation,
            "property_type": property_type,
            "availability_status": "NO_VERIFICADO",
            "commercial_text_cues": sorted({cue.casefold() for cue in _COMMERCIAL_CUE_RE.findall(card_text)}),
            "owner_declaration_cues": owner_cues,
        }
        previous = listing_by_id.get(listing_id)
        if previous is None:
            listing_by_id[listing_id] = item
        else:
            for field in ("title", "comuna"):
                if not previous.get(field) and item.get(field):
                    previous[field] = item[field]
            previous["commercial_text_cues"] = sorted(set(previous["commercial_text_cues"]) | set(item["commercial_text_cues"]))
            previous["owner_declaration_cues"] = sorted(set(previous["owner_declaration_cues"]) | set(owner_cues))

    next_anchor = None
    has_pagination_controls = False
    for anchor in root.find_all("a", href=True):
        rel = " ".join(anchor.get("rel") or [])
        label = " ".join((
            str(anchor.get("aria-label") or ""),
            str(anchor.get("title") or ""),
            anchor.get_text(" ", strip=True),
        )).casefold()
        if "page" in str(anchor.get("href") or "").lower() or "pagination" in " ".join(anchor.get("class") or []).lower():
            has_pagination_controls = True
        if "next" in rel.lower() or re.search(r"\b(?:siguiente|next|p[aá]gina siguiente)\b", label, re.I):
            next_anchor = anchor
            break

    next_url = ""
    if next_anchor:
        candidate = urljoin(canonical_profile_url, str(next_anchor.get("href") or ""))
        parsed = urlparse(candidate)
        if parsed.hostname in {"www.yapo.cl", "yapo.cl"} and _PROFILE_PATH_RE.fullmatch(parsed.path):
            if _PROFILE_PATH_RE.fullmatch(parsed.path).group(1) == str(seller_profile_id):
                next_url = candidate
    explicit_empty = bool(re.search(
        r"\b(?:no hay|no tiene|sin)\s+(?:mas\s+)?(?:anuncios|publicaciones|avisos)\b",
        " ".join(root.get_text(" ", strip=True).split()),
        re.I,
    ))
    # An unrecognized next link is not evidence of a complete enumeration.
    pagination_end_signal = bool(not next_anchor and (has_pagination_controls or explicit_empty))
    return {
        "seller_profile_id": str(seller_profile_id),
        "seller_profile_url": canonical_profile_url,
        "listings": list(listing_by_id.values()),
        "observed_listing_count": len(listing_by_id),
        "observed_listing_ids": list(listing_by_id),
        "observed_communes": sorted({item["comuna"] for item in listing_by_id.values() if item["comuna"]}),
        "observed_operations": sorted({item["operation"] for item in listing_by_id.values()}),
        "observed_property_types": sorted({item["property_type"] for item in listing_by_id.values()}),
        "commercial_text_cues": sorted({
            cue for item in listing_by_id.values() for cue in item["commercial_text_cues"]
        }),
        "commercial_cue_listing_count": sum(bool(item["commercial_text_cues"]) for item in listing_by_id.values()),
        "profile_owner_declaration_cues": sorted({
            cue for item in listing_by_id.values() for cue in item["owner_declaration_cues"]
        }),
        "profile_owner_declaration_listing_count": sum(bool(item["owner_declaration_cues"]) for item in listing_by_id.values()),
        "potential_exact_duplicate_groups": _exact_duplicate_profile_cards(list(listing_by_id.values())),
        "next_page_url": next_url,
        "has_pagination_controls": has_pagination_controls,
        "pagination_end_signal": pagination_end_signal,
        "profile_enumeration_complete": pagination_end_signal,
        "enumeration_scope": "exact_seller_profile_page",
    }


def fetch_publisher_profile_history(
    seller_profile_id: str,
    seller_profile_url: str,
    config: Any,
    *,
    batch_id: str,
    max_pages: int | None = None,
) -> dict[str, Any]:
    """Fetch a profile through the explicit FlashProxy endpoint; fail closed if absent."""
    profile_id = str(seller_profile_id or "").strip()
    if not profile_id:
        return {"status": "NO_VERIFICADO", "reason": "missing_seller_profile_id", "observed_listing_count": 0}
    try:
        page_url = _profile_url(profile_id, seller_profile_url)
    except ValueError as exc:
        return {"status": "NO_VERIFICADO", "reason": str(exc), "observed_listing_count": 0}

    flashproxy_url = str(getattr(config, "flashproxy_proxy_url", "") or "").strip()
    if not flashproxy_url:
        return {
            "seller_profile_id": profile_id,
            "seller_profile_url": page_url,
            "status": "NO_VERIFICADO",
            "reason": "flashproxy_not_configured",
            "observed_listing_count": 0,
            "observed_listing_ids": [],
            "profile_enumeration_complete": False,
            "enumeration_scope": "not_requested",
        }

    proxy_manager = ProxyManager([flashproxy_url], provider="flashproxy")
    if not proxy_manager.has_proxies():
        return {
            "seller_profile_id": profile_id,
            "seller_profile_url": page_url,
            "status": "NO_VERIFICADO",
            "reason": "invalid_flashproxy_configuration",
            "observed_listing_count": 0,
            "observed_listing_ids": [],
            "profile_enumeration_complete": False,
            "enumeration_scope": "not_requested",
        }

    page_limit = max(1, min(int(max_pages or getattr(config, "yapo_profile_max_pages", 3) or 3), 5))
    combined: dict[str, dict[str, Any]] = {}
    pages: list[str] = []
    current_url = page_url
    end_signal = False
    source = "flashproxy"
    observed_at = ""
    for page_number in range(1, page_limit + 1):
        if current_url in pages:
            end_signal = False
            break
        result: DownloadResult = download_html(
            current_url,
            config,
            proxy_manager,
            batch_id=f"profile_{profile_id}_{batch_id}",
        )
        source = result.fetch_source
        resolved_url = str(getattr(result, "resolved_url", "") or "")
        if resolved_url:
            try:
                _profile_url(profile_id, resolved_url)
            except ValueError:
                return {
                    "seller_profile_id": profile_id, "seller_profile_url": page_url,
                    "status": "NO_VERIFICADO", "reason": "profile_redirect_identity_mismatch",
                    "observed_listing_count": 0, "observed_listing_ids": [],
                    "profile_enumeration_complete": False,
                }
        if result.validation_status in {"INVALID", "BLOCKED", "LISTING_REMOVED"}:
            return {
                "seller_profile_id": profile_id,
                "seller_profile_url": page_url,
                "status": "NO_VERIFICADO",
                "reason": f"profile_page_{result.validation_status.lower()}",
                "observed_listing_count": len(combined),
                "observed_listing_ids": list(combined),
                "profile_enumeration_complete": False,
                "pages_observed": pages,
                "availability_status": "NO_VERIFICADO",
            }
        parsed = parse_publisher_profile_page(result.html, seller_profile_id=profile_id, profile_url=current_url)
        pages.append(current_url)
        for item in parsed["listings"]:
            combined.setdefault(item["listing_id"], item)
        if result.fetch_source != "cache":
            observed_at = datetime.now(timezone.utc).isoformat()
        elif not observed_at and result.html_path.exists():
            observed_at = datetime.fromtimestamp(result.html_path.stat().st_mtime, timezone.utc).isoformat()
        current_url = parsed.get("next_page_url") or ""
        end_signal = bool(parsed.get("pagination_end_signal"))
        if not current_url:
            break

    page_limit_reached = bool(current_url and len(pages) >= page_limit)
    listings = list(combined.values())
    complete = end_signal and not page_limit_reached
    context: dict[str, Any] = {
        "seller_profile_id": profile_id,
        "seller_profile_url": page_url,
        "status": "OBSERVED" if listings else "NO_VERIFICADO",
        "reason": "profile_page_observed" if listings else "no_listing_links_found",
        "profile_source": source,
        "profile_observed_at": observed_at,
        "observed_listing_count": len(listings),
        "observed_listing_ids": sorted(combined),
        "observed_listings": listings,
        "observed_communes": sorted({item["comuna"] for item in listings if item["comuna"]}),
        "observed_operations": sorted({item["operation"] for item in listings}),
        "observed_property_types": sorted({item["property_type"] for item in listings}),
        "profile_commercial_text_cues": sorted({
            cue for item in listings for cue in item["commercial_text_cues"]
        }),
        "profile_active_listing_count": None,
        "profile_status_unknown_count": len(listings),
        "pages_observed": pages,
        "pages_limit": page_limit,
        "profile_enumeration_complete": complete,
        "enumeration_scope": "exact_seller_profile_page",
        "enumeration_note": "Observed count is a lower bound unless pagination_end_signal is true.",
    }
    if complete:
        context["distinct_listing_count"] = len(listings)
        context["enumeration_complete"] = True
    return context


def enrich_batch_publisher_profiles(
    records: list[dict[str, Any]],
    config: Any,
    *,
    batch_id: str,
    skip_known_identity: bool = False,
) -> dict[str, Any]:
    """Cache one profile lookup per exact ID and attach the observed scope to each listing."""
    groups: dict[str, list[int]] = defaultdict(list)
    for index, record in enumerate(records):
        profile_id = str(record.get("seller_profile_id") or "").strip()
        if profile_id:
            groups[profile_id].append(index)
    lookup_enabled = bool(getattr(config, "yapo_profile_lookup_enabled", False))
    maximum = max(0, min(int(getattr(config, "yapo_profile_max_profiles", 12) or 0), 50)) if lookup_enabled else 0
    # Resolve ambiguous commercial identities before spending the limited
    # profile budget on advertisers already classified with strong evidence.
    def profile_priority(profile_id: str) -> tuple[int, int, int, str]:
        indexes = groups[profile_id]
        audit_priority = max(
            int(records[index].get("_profile_audit_priority") or 0)
            for index in indexes
        )
        uncertain = sum(
            str((records[index].get("classification") or {}).get("state") or "").upper() == "INCIERTO"
            for index in indexes
        )
        return (-audit_priority, -uncertain, -len(indexes), profile_id)

    resolved_identity = set()
    if skip_known_identity:
        from .operational_classifier import identity_gate, multiple_ads_gate
        def already_decisive(i):
            record = records[i]
            row = {**(record.get("details") or {}),
                   **{k: v for k, v in record.items() if k != "details" and v not in (None, "", [], {})}}
            return bool(identity_gate(row) or multiple_ads_gate(row)[0])
        for profile_id, indexes in groups.items():
            if all(already_decisive(i) for i in indexes):
                resolved_identity.add(profile_id)
    ordered = sorted(set(groups) - resolved_identity, key=profile_priority)
    cache: dict[str, dict[str, Any]] = {}
    looked_up = 0
    attempted = 0
    failed = 0
    skipped_after_block = 0
    stop_after_block = False
    for profile_id in ordered[:maximum]:
        if stop_after_block:
            cache[profile_id] = {
                "seller_profile_id": profile_id,
                "status": "NO_VERIFICADO",
                "reason": "profile_requests_stopped_after_block",
                "observed_listing_count": 0,
                "profile_enumeration_complete": False,
                "availability_status": "NO_VERIFICADO",
            }
            skipped_after_block += 1
            continue
        first = records[groups[profile_id][0]]
        profile_url = str(first.get("seller_profile_url") or f"/user/profile/id/{profile_id}")
        attempted += 1
        try:
            cache[profile_id] = fetch_publisher_profile_history(
                profile_id,
                profile_url,
                config,
                batch_id=batch_id,
            )
        except Exception as exc:
            error_text = str(exc).upper()
            blocked = any(marker in error_text for marker in (
                "YAPO_BLOCKED", "HTTP 403", "HTTP 407", "HTTP 429", "HTTP 451",
            ))
            reason = "profile_proxy_blocked" if blocked else f"profile_request_failed:{type(exc).__name__}"
            cache[profile_id] = {
                "seller_profile_id": profile_id,
                "status": "NO_VERIFICADO",
                "reason": reason,
                "observed_listing_count": 0,
                "profile_enumeration_complete": False,
                "availability_status": "NO_VERIFICADO",
            }
            failed += 1
            stop_after_block = blocked
        if cache[profile_id].get("reason") == "profile_page_blocked":
            stop_after_block = True
        looked_up += int(cache[profile_id].get("status") == "OBSERVED")
    for profile_id, indexes in groups.items():
        local_ids = list(dict.fromkeys(str(records[index].get("listing_id") or "") for index in indexes if records[index].get("listing_id")))
        remote = cache.get(profile_id)
        for index in indexes:
            record = records[index]
            existing = dict(record.get("publisher_profile_context") or {})
            local_context = {
                "seller_profile_id": profile_id,
                "local_batch_distinct_listing_count": len(local_ids),
                "local_batch_listing_ids": local_ids,
                "local_batch_scope": "current_search_batch",
                "profile_enumeration_complete": False,
                "profile_status": "NO_VERIFICADO",
                "profile_reason": ("profile_lookup_disabled" if not lookup_enabled else
                                   "profile_request_limit_reached" if profile_id not in cache else "profile_not_observed"),
            }
            if remote is not None:
                local_context.update(remote)
            # Never mix an old profile's evidence with a new identity or failed lookup.
            if remote is not None or str(existing.get("seller_profile_id") or "") != profile_id:
                existing = {}
            elif existing.get("status") == "OBSERVED":
                local_context["previous_profile_snapshot"] = existing
                existing = {}
            record["publisher_profile_context"] = {**existing, **local_context}
            if isinstance(record.get("details"), dict):
                record["details"]["publisher_profile_context"] = dict(record["publisher_profile_context"])
    return {
        "mode": "enabled" if lookup_enabled else "disabled_by_default",
        "profile_lookup_enabled": lookup_enabled,
        "distinct_seller_profile_ids": len(groups),
        "profiles_skipped_decisive_identity": len(resolved_identity),
        "profile_requests_attempted": attempted,
        "profile_requests_failed": failed,
        "profile_requests_skipped_after_block": skipped_after_block,
        "stopped_on_profile_block": stop_after_block,
        "profile_pages_observed": looked_up,
        "profile_limit": maximum,
        "profiles_with_complete_enumeration": sum(
            bool(context.get("profile_enumeration_complete")) for context in cache.values()
        ),
        "flashproxy_configured": bool(str(getattr(config, "flashproxy_proxy_url", "") or "").strip()),
    }
