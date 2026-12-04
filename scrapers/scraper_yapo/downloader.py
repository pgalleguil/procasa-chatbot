from __future__ import annotations

import hashlib
import html as html_lib
import json
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from bs4 import BeautifulSoup

try:
    import requests  # type: ignore
except Exception:  # pragma: no cover
    requests = None  # type: ignore

try:
    from .classifier_rules import load_rule_sets
    from .config import AppConfig
    from .proxy_manager import ProxyChoice, ProxyManager
    from .request_control import ProxyRequestController, ProxyRequestsStopped
except ImportError:  # direct script execution
    from classifier_rules import load_rule_sets
    from config import AppConfig
    from proxy_manager import ProxyChoice, ProxyManager
    from request_control import ProxyRequestController, ProxyRequestsStopped

# HTTP 403/429 responses are rejected explicitly below. These HTML markers are
# reserved for challenge pages returned with HTTP 200; generic words such as
# "blocked" and "forbidden" are intentionally not searched across source HTML
# because they commonly occur in scripts, styles, and resource URLs.
BLOCK_VISIBLE_PATTERNS = (
    "verify you are human",
    "captcha challenge",
    "access denied",
    "access forbidden",
    "too many requests",
    "your request has been blocked",
    "your request was blocked",
)

BLOCK_HTML_MARKERS = (
    "cf-chl-captcha",
    "/cdn-cgi/challenge-platform/",
    "cf-browser-verification",
)

HTML_HINTS = (
    "<html",
    "<!doctype html",
)
_RELATED_BLOCK_RE = re.compile(r"related|recomend|similar|sugerid|carousel|listing-card|ad-tile", re.I)
_INACTIVE_STATUS_RE = re.compile(
    r"\b(?:este anuncio|esta publicacion|este aviso)\s+(?:esta|se encuentra|fue|ha sido|ya no esta|no esta)\s+"
    r"(?:desactivad[oa]|retirad[oa]|eliminad[oa]|no disponible|disponible)\b|"
    r"\b(?:anuncio|aviso|publicacion)\s+(?:fue|ha sido|esta)\s+(?:retirad[oa]|eliminad[oa]|desactivad[oa])\b"
)
_ACTIVE_STATUS_RE = re.compile(r"\b(?:este anuncio|esta publicacion|este aviso)\s+(?:esta|permanece)\s+activo\b")
_INACTIVE_BADGE_RE = re.compile(r"\b(?:vendid[oa]|retirad[oa]|desactivad[oa]|eliminad[oa]|no disponible)\b")
_STATUS_NODE_RE = re.compile(r"status|availability|available|inactive|removed|sold|estado|availability|alert|notice", re.I)
LISTING_DETAIL_HREF_RE = re.compile(
    r"(?:href|data-href)\s*=\s*['\"][^'\"]*?/bienes-raices-(?:venta|alquiler)-"
    r"[^'\"<>\s]*?/\D*\d{6,}(?:[/?#][^'\"<>\s]*)?['\"]",
    re.I,
)


@dataclass(slots=True)
class DownloadResult:
    url: str
    html: str
    status_code: int | None
    fetch_source: str
    html_path: Path
    validation_status: str
    validation_reason: str
    blocked: bool = False
    proxy_provider: str = "unknown"
    availability_status: str = "NO_VERIFICADO"
    availability_checked_at: str = ""
    availability_source: str = ""
    availability_evidence: list[str] = field(default_factory=list)
    resolved_url: str = ""


def md5_url(url: str) -> str:
    return hashlib.md5(url.encode("utf-8")).hexdigest()


def html_path_for_url(url: str, config: AppConfig, batch_id: str | None = None) -> Path:
    fid = md5_url(url)
    if batch_id:
        return config.html_dumps_dir / batch_id / f"{fid}.html"
    return config.html_dumps_dir / f"{fid}.html"


def find_valid_cached_html_path(
    url: str,
    config: AppConfig,
    batch_id: str | None = None,
) -> Path | None:
    """Reuse a validated detail dump from an earlier batch without refetching it."""
    current_path = html_path_for_url(url, config, batch_id=batch_id)
    candidates = [current_path]
    parsed = urlparse(url)
    is_detail = bool(re.search(r"/\d{6,}/?$", parsed.path)) and "searchresult" not in parsed.path.lower()
    if is_detail:
        digest = f"{md5_url(url)}.html"
        candidates.extend((config.html_dumps_dir / digest, *config.html_dumps_dir.glob(f"*/{digest}")))

    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen or not candidate.is_file():
            continue
        seen.add(candidate)
        try:
            validation = validate_html_for_url(candidate.read_text(encoding="utf-8", errors="replace"), url)
        except OSError:
            continue
        if validation["status"] in {"OK", "LISTING_REMOVED"}:
            return candidate
    return None


def _load_removed_patterns() -> list[str]:
    rule_sets = load_rule_sets()
    return [str(item) for item in rule_sets.get("listing_removed_patterns", []) if str(item).strip()]


def _plain_primary_listing_text(source: str) -> tuple[str, list[str]]:
    """Return primary-page visible text and status-node text, excluding related ads."""
    soup = BeautifulSoup(source or "", "html.parser")
    primary = soup.find("main") or soup.select_one('[itemtype*="Product"]') or soup.body or soup
    for node in list(primary.find_all(["script", "style", "noscript"])):
        node.decompose()
    for node in list(primary.find_all(True)):
        if node.attrs is None:  # a related ancestor may already have decomposed this node
            continue
        attrs = " ".join((
            str(node.get("id") or ""),
            " ".join(str(value) for value in (node.get("class") or [])),
            str(node.get("data-testid") or ""),
            str(node.get("aria-label") or ""),
        ))
        if node is not primary and _RELATED_BLOCK_RE.search(attrs):
            node.decompose()

    text = " ".join(html_lib.unescape(primary.get_text(" ", strip=True)).split())
    status_nodes: list[str] = []
    for node in primary.find_all(True):
        attrs = " ".join((
            str(node.get("id") or ""),
            " ".join(str(value) for value in (node.get("class") or [])),
            str(node.get("data-testid") or ""),
            str(node.get("role") or ""),
            str(node.get("data-status") or ""),
            str(node.get("aria-label") or ""),
        ))
        node_text = " ".join(node.get_text(" ", strip=True).split())
        if node_text and (_STATUS_NODE_RE.search(attrs) or str(node.get("role") or "").lower() == "alert"):
            status_nodes.append(node_text)
    return text, list(dict.fromkeys(status_nodes))


def _configured_status_message(status_nodes: list[str]) -> str:
    for text in status_nodes:
        for pattern in _load_removed_patterns():
            normalized_pattern = _normalize_status_text(pattern)[0].strip()
            if not normalized_pattern:
                continue
            evidence = _matched_original_text(text, re.compile(re.escape(normalized_pattern)))
            if evidence:
                return evidence
    return ""


def _normalize_status_text(value: str) -> tuple[str, list[int]]:
    normalized: list[str] = []
    offsets: list[int] = []
    for index, char in enumerate(value.casefold()):
        for item in unicodedata.normalize("NFKD", char):
            if not unicodedata.combining(item):
                normalized.append(item)
                offsets.append(index)
    return "".join(normalized), offsets


def _matched_original_text(value: str, pattern: re.Pattern[str]) -> str:
    normalized, offsets = _normalize_status_text(value)
    match = pattern.search(normalized)
    if not match or not offsets:
        return ""
    start = offsets[match.start()]
    end = offsets[min(match.end() - 1, len(offsets) - 1)] + 1
    return value[start:end].strip()


def assess_yapo_availability(
    source: str,
    *,
    fetch_source: str,
    validation_status: str = "OK",
    status_code: int | None = None,
    checked_at: str | None = None,
    flashproxy_verified: bool = False,
    detail_page: bool = False,
) -> dict[str, Any]:
    """Assess only explicit primary-listing status; cached HTML is never current proof."""
    visible, status_nodes = _plain_primary_listing_text(source)
    texts = [visible, *status_nodes]
    inactive_evidence = next(
        (match for text in texts if (match := _matched_original_text(text, _INACTIVE_STATUS_RE))),
        "",
    )
    if not inactive_evidence:
        inactive_evidence = next(
            (match for text in status_nodes if (match := _matched_original_text(text, _INACTIVE_BADGE_RE))),
            "",
        )
    if not inactive_evidence:
        inactive_evidence = _configured_status_message(status_nodes)
    if not inactive_evidence and validation_status == "LISTING_REMOVED":
        inactive_evidence = "fresh_html_validation:listing_removed"
    active_evidence = next(
        (match for text in status_nodes if (match := _matched_original_text(text, _ACTIVE_STATUS_RE))),
        "",
    )
    live_source = fetch_source == "flashproxy" or flashproxy_verified is True
    evidence_source = "flashproxy" if live_source else (fetch_source or "unknown")
    check_time = checked_at or (datetime.now(timezone.utc).isoformat() if live_source else "")
    if not live_source or status_code is not None and status_code >= 400:
        evidence = ["cached_or_non_live_html_does_not_confirm_current_availability"]
        if inactive_evidence:
            evidence.append(f"historical_status_message:{inactive_evidence}")
        return {
            "availability_status": "NO_VERIFICADO",
            "availability_checked_at": "",
            "availability_source": evidence_source,
            "availability_evidence": evidence,
        }
    if validation_status in {"INVALID", "BLOCKED"}:
        return {
            "availability_status": "NO_VERIFICADO",
            "availability_checked_at": check_time,
            "availability_source": evidence_source,
            "availability_evidence": [f"technical_status:{validation_status}"],
        }
    if inactive_evidence:
        return {
            "availability_status": "DESACTIVADO",
            "availability_checked_at": check_time,
            "availability_source": evidence_source,
            "availability_evidence": [inactive_evidence],
        }
    if active_evidence:
        return {
            "availability_status": "ACTIVO",
            "availability_checked_at": check_time,
            "availability_source": evidence_source,
            "availability_evidence": [active_evidence],
        }
    if detail_page and validation_status == "OK" and status_code is not None and 200 <= status_code < 300:
        return {
            "availability_status": "ACTIVO",
            "availability_checked_at": check_time,
            "availability_source": evidence_source,
            "availability_evidence": ["fresh_valid_yapo_detail_http_200_without_removed_marker"],
        }
    return {
        "availability_status": "NO_VERIFICADO",
        "availability_checked_at": check_time,
        "availability_source": evidence_source,
        "availability_evidence": ["no_explicit_primary_listing_status"],
    }


def check_yapo_availability_live(
    url: str,
    config: AppConfig,
    proxy_manager: ProxyManager | None = None,
    request_controller: ProxyRequestController | None = None,
) -> dict[str, Any]:
    """Check a listing with a fresh FlashProxy request without reading or writing HTML cache."""
    no_result = {
        "availability_status": "NO_VERIFICADO",
        "availability_checked_at": "",
        "availability_source": "flashproxy",
        "availability_evidence": [],
        "availability_http_status": None,
        "availability_html_validation_status": "",
        "availability_transport_error": "",
        "current_resolved_url": "",
        "current_canonical_url": "",
        "availability_url_changed": False,
        "availability_check_blocked": False,
    }
    if requests is None:
        return {**no_result, "availability_transport_error": "requests_unavailable"}
    if proxy_manager is None or not proxy_manager.has_proxies() or proxy_manager.provider != "flashproxy":
        return {**no_result, "availability_transport_error": "flashproxy_unavailable"}

    proxy = proxy_manager.next_proxy()
    if proxy is None:
        return {**no_result, "availability_transport_error": "flashproxy_unavailable"}
    if request_controller is None:
        return {**no_result, "availability_transport_error": "shared_request_controller_required"}

    session, close_session = _request_session(request_controller)
    response = None
    last_error: Exception | None = None
    try:
        for attempt in range(3):
            lease = request_controller.acquire(
                "requests_availability", url, worker=threading.current_thread().name
            ) if request_controller else None
            try:
                request_controller.mark_transport_handoff(lease, transport="requests.get")
                response = session.get(
                    url, headers=_headers(config), proxies=_requests_proxies(proxy),
                    timeout=config.request_timeout_seconds,
                )
                response_status = int(getattr(response, "status_code", 0) or 0)
                response_headers = getattr(response, "headers", {}) or {}
                response_body = str(getattr(response, "text", "") or "")
                denial_reason = _response_denial_reason(response_status, response, response_body, url=url)
                if lease and request_controller:
                    request_controller.complete(
                        lease,
                        status_code=response_status,
                        response_headers=response_headers,
                        response_bytes=_response_body_size(response),
                        denial_reason=denial_reason,
                    )
                last_error = None
                break
            except ProxyRequestsStopped:
                raise
            except Exception as exc:
                if lease and request_controller:
                    request_controller.complete(lease, error_type=type(exc).__name__)
                last_error = exc
                if attempt < 2:
                    # The shared controller, not a per-worker sleep, determines
                    # when the next retry may actually reach the proxy.
                    continue
        if last_error is not None:
            return {**no_result, "availability_transport_error": type(last_error).__name__}
        if response is None:
            return {**no_result, "availability_transport_error": "empty_response"}

        status_code = int(getattr(response, "status_code", 0) or 0)
        html = str(getattr(response, "text", "") or "")
        final_url = str(getattr(response, "url", "") or url)
        validation = validate_html(html) if 200 <= status_code < 400 else {"status": "INVALID", "reason": f"http_{status_code}"}
        if _response_is_challenge(response):
            validation = {"status": "BLOCKED", "reason": "cf_mitigated_challenge"}
        if validation.get("status") == "OK" and _listing_id_from_url(url) and not _same_yapo_listing_url(final_url, url):
            validation = {"status": "INVALID", "reason": "current_url_redirected_away_from_requested_listing"}
        checked_at = datetime.now(timezone.utc).isoformat()
        availability = assess_yapo_availability(
            html,
            fetch_source="flashproxy",
            validation_status=str(validation.get("status") or "INVALID"),
            status_code=status_code,
            checked_at=checked_at,
            flashproxy_verified=True,
            detail_page=_same_yapo_listing_url(final_url, url),
        )
        if validation.get("status") == "BLOCKED" and request_controller:
            request_controller.stop("HTTP_200_CHALLENGE", source="requests_availability", url=url)

        canonical_url = ""
        if BeautifulSoup is not None and html:
            try:
                soup = BeautifulSoup(html, "html.parser")
                canonical = soup.select_one("link[rel~='canonical'][href]")
                canonical_url = str(canonical.get("href") or "").strip() if canonical else ""
            except Exception:
                canonical_url = ""
        return {
            **availability,
            "availability_http_status": status_code,
            "availability_html_validation_status": str(validation.get("status") or ""),
            "availability_transport_error": "",
            "availability_http_diagnostics": (
                _response_diagnostics(response)
                if status_code >= 400 or validation.get("status") == "BLOCKED" else {}
            ),
            "current_resolved_url": final_url,
            "current_canonical_url": canonical_url,
            "availability_url_changed": bool(
                (canonical_url and canonical_url.rstrip("/") != url.rstrip("/"))
                or (final_url and final_url.rstrip("/") != url.rstrip("/"))
            ),
            "availability_check_blocked": status_code in {401, 403, 407, 429, 451}
            or validation.get("status") == "BLOCKED",
        }
    finally:
        if close_session:
            _close_session(session)


def _has_listing_detail_evidence(source: str) -> bool:
    return bool(LISTING_DETAIL_HREF_RE.search(source or ""))


def validate_html(html: str, *, search_page_evidence: bool = False) -> dict[str, Any]:
    source = html or ""
    normalized_source = re.sub(r"\s+", " ", source).strip().lower()
    primary_text, status_nodes = _plain_primary_listing_text(source)
    scoped_text = " ".join((primary_text, *status_nodes))
    normalized_scoped = _normalize_status_text(scoped_text)[0]
    removed_patterns = _load_removed_patterns()
    if _INACTIVE_STATUS_RE.search(normalized_scoped) or any(
        _normalize_status_text(pattern)[0] in normalized_scoped for pattern in removed_patterns
    ) or any(_matched_original_text(text, _INACTIVE_BADGE_RE) for text in status_nodes):
        return {"status": "LISTING_REMOVED", "reason": "listing_removed_text"}

    # Inspect rendered markup/text without script/style content for human-facing
    # block messages. Normal Yapo pages can reference the Cloudflare challenge
    # platform from an ordinary application script, so a raw source marker is
    # only blocking when the page does not also contain listing evidence.
    visible_source = re.sub(r"(?is)<(script|style|noscript)\b[^>]*>.*?</\1\s*>", " ", source)
    visible_normalized = re.sub(r"\s+", " ", visible_source).strip().lower()
    raw_block_signal = any(marker in normalized_source for marker in BLOCK_HTML_MARKERS)
    visible_block_signal = any(marker in visible_normalized for marker in BLOCK_HTML_MARKERS)
    if visible_block_signal or (raw_block_signal and not search_page_evidence and not _has_listing_detail_evidence(source)):
        return {"status": "BLOCKED", "reason": "strong_block_signal"}
    visible_text = re.sub(r"(?s)<[^>]+>", " ", visible_source)
    visible_text = re.sub(r"\s+", " ", visible_text).strip().lower()
    if any(pattern in visible_text for pattern in BLOCK_VISIBLE_PATTERNS):
        return {"status": "BLOCKED", "reason": "strong_block_signal"}
    if len(normalized_source) < 200:
        return {"status": "INVALID", "reason": "too_short"}
    if not any(pattern in normalized_source for pattern in HTML_HINTS):
        return {"status": "INVALID", "reason": "not_html"}
    return {"status": "OK", "reason": "valid_html"}


def is_search_page_url(url: str) -> bool:
    path = urlparse(str(url or "")).path.lower()
    return ("searchresult" in path or
            ("bienes-raices-" in path and not re.search(r"/\d{6,}/?$", path)))


def validate_search_html(html: str) -> dict[str, Any]:
    """Detect interstitials on search pages using rendered DOM, not script URLs."""
    source = html or ""
    soup = BeautifulSoup(source, "html.parser")
    title = " ".join(soup.title.stripped_strings).lower() if soup.title else ""
    raw = source.lower()
    challenge_marker = any(marker in raw for marker in BLOCK_HTML_MARKERS)
    challenge_ui = bool(soup.select_one(
        'form#challenge-form, #cf-challenge-running, #cf-please-wait, '
        '#challenge-stage, #cf-chl-captcha'
    ))
    challenge_title = any(phrase in title for phrase in (
        "just a moment", "attention required", "verify you are human",
        "checking your browser", "verifica que eres humano"
    ))
    canonical = soup.select_one('link[rel="canonical"][href]')
    canonical_url = str(canonical.get("href") or "") if canonical else ""
    canonical_search = (
        bool(canonical_url) and
        (urlparse(canonical_url).hostname in {"yapo.cl", "www.yapo.cl"}
         or canonical_url.startswith("/")) and is_search_page_url(canonical_url)
    )
    # An href appearing in a script string is not a DOM listing link.
    actual_results = any(
        bool(LISTING_DETAIL_HREF_RE.search(str(a)))
        for a in soup.select("a[href]")
    )
    if (challenge_ui or (challenge_title and challenge_marker)
            or (challenge_marker and "captcha" in raw
                and not canonical_search and not actual_results)):
        return {"status": "BLOCKED", "reason": "search_http_200_challenge"}
    return validate_html(source, search_page_evidence=canonical_search or actual_results)


def validate_html_for_url(html: str, url: str) -> dict[str, Any]:
    return validate_search_html(html) if is_search_page_url(url) else validate_html(html)


def _headers(config: AppConfig) -> dict[str, str]:
    headers = {
        "User-Agent": config.user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-CL,es;q=0.9,en;q=0.7",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    headers.update(config.extra_headers())
    return headers


def _requests_proxies(proxy: ProxyChoice | None) -> dict[str, str] | None:
    if proxy is None:
        return None
    return proxy.requests_proxies


def _request_session(
    request_controller: ProxyRequestController | None,
) -> tuple[Any, bool]:
    """Return a reusable per-worker session, or a caller-owned fallback."""
    if requests is None:
        raise RuntimeError("requests_unavailable")
    if request_controller is not None:
        return request_controller.http_session(requests.Session), False
    session = requests.Session()
    session.trust_env = False
    return session, True


def _close_session(session: Any) -> None:
    """Close only caller-owned sessions; pooled worker sessions live until controller shutdown."""
    close = getattr(session, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:
        # Cleanup must not mask the HTTP result or the original exception.
        pass


def _response_body_size(response: Any) -> int:
    body = getattr(response, "content", None)
    if isinstance(body, (bytes, bytearray)):
        return len(body)
    return len(str(getattr(response, "text", "") or "").encode("utf-8"))


def _listing_id_from_url(url: str) -> str:
    match = re.search(r"/(\d{6,})/?$", urlparse(url).path)
    return match.group(1) if match else ""


def _same_yapo_listing_url(candidate_url: str, requested_url: str) -> bool:
    host = (urlparse(candidate_url).hostname or "").casefold()
    requested_id = _listing_id_from_url(requested_url)
    candidate_id = _listing_id_from_url(candidate_url)
    return (host == "yapo.cl" or host.endswith(".yapo.cl")) and bool(requested_id and candidate_id == requested_id)


SAFE_DIAGNOSTIC_HEADERS = frozenset({
    "cf-ray", "cf-mitigated", "server", "retry-after", "content-type", "via",
})


def _response_diagnostics(response: Any) -> dict[str, Any]:
    headers = getattr(response, "headers", None) or {}
    safe_headers = {
        str(key).strip().lower(): " ".join(str(value or "").split())[:256]
        for key, value in headers.items()
        if str(key).strip().lower() in SAFE_DIAGNOSTIC_HEADERS
    }
    elapsed = getattr(response, "elapsed", None)
    elapsed_seconds = elapsed.total_seconds() if callable(getattr(elapsed, "total_seconds", None)) else None
    return {
        "status_code": int(getattr(response, "status_code", 0) or 0),
        "response_headers": safe_headers,
        "elapsed_seconds": elapsed_seconds,
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def _response_is_challenge(response: Any) -> bool:
    headers = getattr(response, "headers", None) or {}
    return any(
        str(key).strip().lower() == "cf-mitigated"
        and str(value or "").strip().lower() == "challenge"
        for key, value in headers.items()
    )


def _response_denial_reason(status_code: int, response: Any, body: str = "", *, url: str = "") -> str:
    if int(status_code or 0) in {401, 403, 407, 429, 451}:
        return f"HTTP_{int(status_code)}"
    if _response_is_challenge(response):
        return "CF_MITIGATED_CHALLENGE"
    if int(status_code or 0) == 200 and body and validate_html_for_url(body, url or str(getattr(response, "url", "") or "")).get("status") == "BLOCKED":
        return "HTTP_200_CHALLENGE"
    return ""


def _write_response_diagnostic(
    html_path: Path, status_code: int | None, body: str, *, response: Any = None,
) -> Path:
    suffix = f".http_{status_code}.html" if status_code is not None else ".http_error.html"
    diagnostic_path = html_path.with_suffix(suffix)
    diagnostic_path.write_text(body or "", encoding="utf-8")
    if response is not None:
        diagnostic_path.with_suffix(".json").write_text(
            json.dumps(_response_diagnostics(response), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return diagnostic_path


def download_html(
    url: str,
    config: AppConfig,
    proxy_manager: ProxyManager | None = None,
    *,
    batch_id: str | None = None,
    force_refresh: bool = False,
    request_controller: ProxyRequestController | None = None,
) -> DownloadResult:
    html_path = html_path_for_url(url, config, batch_id=batch_id)
    html_path.parent.mkdir(parents=True, exist_ok=True)
    cached_path = None if force_refresh else find_valid_cached_html_path(url, config, batch_id=batch_id)
    if cached_path is not None:
        html = cached_path.read_text(encoding="utf-8", errors="replace")
        validation = validate_html_for_url(html, url)
        return DownloadResult(
            url=url,
            html=html,
            status_code=200,
            fetch_source="cache",
            html_path=cached_path,
            validation_status=validation["status"],
            validation_reason=validation["reason"],
            blocked=validation["status"] == "BLOCKED",
            proxy_provider="cache",
            resolved_url=url,
            **assess_yapo_availability(html, fetch_source="cache", validation_status=validation["status"]),
        )

    proxy = proxy_manager.next_proxy() if proxy_manager and proxy_manager.has_proxies() else None
    if proxy is None:
        raise RuntimeError("YAPO_PROXY_REQUIRED: no se realiza una conexión directa.")
    if request_controller is None:
        raise RuntimeError("YAPO_REQUEST_CONTROLLER_REQUIRED: se bloqueó una solicitud sin control global.")
    headers = _headers(config)
    timeout = config.request_timeout_seconds

    if requests is not None:
        # Worker count bounds local work; the shared request controller alone
        # decides when a request may reach FlashProxy.
        session, close_session = _request_session(request_controller)
        response = None
        last_error: Exception | None = None
        try:
            for attempt in range(3):
                lease = request_controller.acquire(
                    "requests_detail", url, worker=threading.current_thread().name
                )
                try:
                    request_controller.mark_transport_handoff(lease, transport="requests.get")
                    response = session.get(
                        url, headers=headers, proxies=_requests_proxies(proxy), timeout=timeout
                    )
                    response_status = int(getattr(response, "status_code", 0) or 0)
                    response_headers = getattr(response, "headers", {}) or {}
                    response_body = str(getattr(response, "text", "") or "")
                    denial_reason = _response_denial_reason(response_status, response, response_body)
                    request_controller.complete(
                        lease,
                        status_code=response_status,
                        response_headers=response_headers,
                        response_bytes=_response_body_size(response),
                        denial_reason=denial_reason,
                    )
                    last_error = None
                    break
                except ProxyRequestsStopped:
                    raise
                except Exception as exc:
                    request_controller.complete(lease, error_type=type(exc).__name__)
                    last_error = exc
                    if attempt < 2:
                        # Transport retries use the same endpoint and obtain a
                        # new global rate-limit slot. HTTP denials are never retried.
                        continue
            if last_error is not None:
                raise RuntimeError(f"YAPO_PROXY_REQUEST_FAILED: {type(last_error).__name__}") from None
            if response is None:  # pragma: no cover - defensive for unusual transports
                raise RuntimeError("YAPO_PROXY_REQUEST_FAILED: no response")
            if response.status_code >= 400:
                diagnostic_path = _write_response_diagnostic(
                    html_path,
                    response.status_code,
                    str(getattr(response, "text", "") or ""),
                    response=response,
                )
                if response.status_code == 407:
                    raise RuntimeError(
                        "YAPO_PROXY_AUTH_407: autenticación HTTP del proxy rechazada; "
                        f"respuesta guardada en {diagnostic_path}."
                    )
                if response.status_code in {401, 403, 429, 451}:
                    raise RuntimeError(
                        f"YAPO_BLOCKED: HTTP {response.status_code}; solicitudes detenidas; "
                        f"respuesta guardada en {diagnostic_path}."
                    )
                raise RuntimeError(
                    f"YAPO_HTTP_ERROR: HTTP {response.status_code}; "
                    f"respuesta guardada en {diagnostic_path}."
                )
            response.raise_for_status()
            html = response.text
            validation = validate_html_for_url(html, url)
            if _response_is_challenge(response):
                validation = {"status": "BLOCKED", "reason": "cf_mitigated_challenge"}
            resolved_url = str(getattr(response, "url", "") or url)
            if validation.get("status") == "OK" and _listing_id_from_url(url) and not _same_yapo_listing_url(resolved_url, url):
                validation = {"status": "INVALID", "reason": "detail_redirected_away_from_requested_listing"}
            if validation["status"] == "BLOCKED":
                request_controller.stop("HTTP_200_CHALLENGE", source="requests_detail", url=url)
                _write_response_diagnostic(html_path, response.status_code, html, response=response)
                html_path.with_suffix(".blocked.html").write_text(html, encoding="utf-8")
            elif validation["status"] == "INVALID":
                html_path.with_suffix(".invalid.html").write_text(html, encoding="utf-8")
            else:
                html_path.write_text(html, encoding="utf-8")
            return DownloadResult(
                url=url,
                html=html,
                status_code=response.status_code,
                fetch_source="requests_proxy" if proxy else "requests",
                html_path=html_path,
                validation_status=validation["status"],
                validation_reason=validation["reason"],
                blocked=validation["status"] == "BLOCKED",
                proxy_provider=str(getattr(proxy_manager, "provider", "generic") or "generic"),
                resolved_url=resolved_url,
                **assess_yapo_availability(
                    html,
                    fetch_source="requests_proxy",
                    validation_status=validation["status"],
                    status_code=response.status_code,
                    flashproxy_verified=str(getattr(proxy_manager, "provider", "")) == "flashproxy",
                    detail_page=bool(_listing_id_from_url(url)),
                ),
            )
        finally:
            if close_session:
                _close_session(session)

    # urllib has no safe proxy configuration here. Fail closed rather than
    # silently bypassing the configured proxy.
    raise RuntimeError("YAPO_PROXY_TRANSPORT_UNAVAILABLE: requests is required for proxy-only access.")
