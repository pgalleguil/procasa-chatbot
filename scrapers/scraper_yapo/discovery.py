from __future__ import annotations

import asyncio
import json
import re
import threading
import unicodedata
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

try:
    from .classifier_rules import load_rule_sets
    from .config import AppConfig
    from .downloader import DownloadResult, download_html, html_path_for_url, validate_html, validate_search_html, validate_html_for_url
    from .proxy_manager import ProxyManager
    from .request_control import ProxyRequestController, ProxyRequestsStopped
except ImportError:  # direct script execution
    from classifier_rules import load_rule_sets
    from config import AppConfig
    from downloader import DownloadResult, download_html, html_path_for_url, validate_html, validate_search_html, validate_html_for_url
    from proxy_manager import ProxyManager
    from request_control import ProxyRequestController, ProxyRequestsStopped


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_url(url: str) -> str:
    parsed = urlparse(url.strip())
    return urlunparse(parsed._replace(fragment=""))


def _same_yapo_page_url(left: str, right: str) -> bool:
    """Compare Yapo page identity despite equivalent query percent-encoding."""
    left_parsed = urlparse(normalize_yapo_url(left))
    right_parsed = urlparse(normalize_yapo_url(right))
    return (
        (left_parsed.hostname or "").lower() == (right_parsed.hostname or "").lower()
        and left_parsed.path.rstrip("/") == right_parsed.path.rstrip("/")
        and sorted(parse_qsl(left_parsed.query, keep_blank_values=True))
        == sorted(parse_qsl(right_parsed.query, keep_blank_values=True))
    )


def _sanitize_query(text: str) -> str:
    return re.sub(r"\s+", "+", text.strip().lower())


def load_default_search_terms() -> list[str]:
    terms = load_rule_sets().get("search_terms", [])
    return [str(item) for item in terms if str(item).strip()]


def build_default_start_urls(config: AppConfig) -> list[str]:
    template = config.yapo_search_url_template
    return [template.format(query=_sanitize_query(term)) for term in load_default_search_terms()]


def is_listing_detail_url(url: str) -> bool:
    low = url.lower()
    if not any(prefix in low for prefix in (
        "/bienes-raices-venta-de-propiedades", "/bienes-raices-alquiler-",
    )):
        return False
    if "/searchresult/" in low:
        return False
    parsed = urlparse(url)
    if parsed.hostname and parsed.hostname not in {"www.yapo.cl", "yapo.cl"}:
        return False
    return bool(re.search(r"/\d{6,}$", parsed.path.rstrip("/")))


def normalize_yapo_url(href: str, base_url: str = "https://www.yapo.cl") -> str:
    full = urljoin(base_url, href.strip())
    parsed = urlparse(full)._replace(fragment="")
    query_items = parse_qsl(parsed.query, keep_blank_values=True)
    clean_query = [(k, v) for k, v in query_items if not k.lower().startswith("utm_") and k.lower() not in {"clid", "gclid", "fbclid"}]
    return urlunparse(parsed._replace(query=urlencode(clean_query)))


def _norm_commune(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def _discovery_commune_evidence(value: str, target_communes: set[str]) -> str:
    """A listing-card location is advisory; compound or missing values stay pending."""
    value = (value or "").strip()
    if not value:
        return "pending_missing"
    normalized = _norm_commune(value)
    for target in target_communes:
        if normalized == target:
            return "possible_match"
        if normalized.startswith(target + "-"):
            return "pending_compound"
    if "," in value or "/" in value or "|" in value:
        return "pending_compound"
    return "clear_other_commune"


def _extract_listing_urls_detailed(html: str, page_url: str) -> tuple[list[dict[str, str]], int, int]:
    soup = BeautifulSoup(html, "html.parser")
    anchors = soup.find_all("a", href=True)
    candidates: list[dict[str, str]] = []
    for tile in soup.select(".d3-ad-tile"):
        full_url = ""
        for anchor in tile.find_all("a", href=True):
            candidate = normalize_yapo_url(str(anchor.get("href") or ""), page_url)
            if is_listing_detail_url(candidate):
                full_url = candidate
                break
        if not full_url:
            continue
        location = tile.select_one(".d3-ad-tile__location")
        title = tile.select_one(".d3-ad-tile__title")
        seller = tile.select_one(".d3-ad-tile__seller")
        candidates.append({
            "url": full_url,
            "discovery_comuna": location.get_text(" ", strip=True) if location else "",
            "discovery_title": title.get_text(" ", strip=True) if title else "",
            "discovery_seller": seller.get_text(" ", strip=True) if seller else "",
        })
    if not candidates:
        for anchor in anchors:
            full_url = normalize_yapo_url(str(anchor.get("href") or ""), page_url)
            if is_listing_detail_url(full_url):
                candidates.append({"url": full_url, "discovery_comuna": "", "discovery_title": "", "discovery_seller": ""})
    seen: set[str] = set()
    deduped: list[dict[str, str]] = []
    duplicates = 0
    for item in candidates:
        if item["url"] in seen:
            duplicates += 1
        else:
            seen.add(item["url"])
            deduped.append(item)
    return deduped, len(anchors), duplicates


def _extract_listing_urls(html: str, page_url: str) -> tuple[list[dict[str, str]], int]:
    records, anchor_count, _ = _extract_listing_urls_detailed(html, page_url)
    return records, anchor_count


_PAGINATION_URL_ATTRIBUTES = (
    "href",
    "data-href",
    "data-url",
    "data-next",
    "data-next-url",
    "data-next-href",
    "data-page-url",
    "data-pagination-url",
)
_NEXT_KEY_NAMES = {
    "next",
    "nexthref",
    "nextlink",
    "nextpageurl",
    "nexturl",
    "nextpagehref",
    "nextpagelink",
    "nextpaginationurl",
}
_CURRENT_PAGE_KEY_NAMES = {"currentpage", "currentpagenumber", "pagecurrent"}
_TOTAL_PAGE_KEY_NAMES = {"pagecount", "pagecounttotal", "totalpages", "totalpagecount"}
_NEXT_LABEL_RE = re.compile(r"(?:^|[\s_-])(next|siguiente|proxim(?:a|o)|p(?:á|a)gina\s+siguiente)(?:$|[\s_-])", re.I)


def _compact_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _looks_like_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or candidate.startswith(("#", "javascript:", "mailto:", "tel:")):
        return False
    parsed = urlparse(candidate)
    return bool(parsed.scheme in {"http", "https"} or candidate.startswith(("/", "?", "./", "../")))


def _explicit_pagination_url(node: Any, page_url: str) -> str | None:
    for attribute in _PAGINATION_URL_ATTRIBUTES:
        value = node.get(attribute)
        if _looks_like_url(value):
            return _normalize_url(urljoin(page_url, str(value).strip()))
    return None


def _node_is_disabled(node: Any) -> bool:
    aria_disabled = str(node.get("aria-disabled") or "").strip().lower()
    if aria_disabled == "true" or node.has_attr("disabled"):
        return True
    classes = " ".join(node.get("class") or []).lower()
    return bool(re.search(r"(?:^|[\s_-])disabled(?:$|[\s_-])", classes))


def _node_label(node: Any) -> str:
    values = [
        node.get_text(" ", strip=True),
        str(node.get("aria-label") or ""),
        str(node.get("title") or ""),
        str(node.get("data-testid") or ""),
        " ".join(node.get("class") or []),
        str(node.get("id") or ""),
    ]
    return " ".join(value for value in values if value).strip().lower()


def _fold_pagination_label(value: str) -> str:
    return unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode().lower()


def _node_is_next_control(node: Any, *, allow_arrows: bool = False) -> bool:
    text = _fold_pagination_label(node.get_text(" ", strip=True))
    attributes = " ".join(
        str(node.get(attribute) or "")
        for attribute in ("aria-label", "title", "data-testid", "class", "id")
    )
    folded_attributes = _fold_pagination_label(attributes)
    if re.search(r"\b(?:next|previous)\s+slide\b", text) or re.search(
        r"\b(?:next|previous)\s+slide\b", folded_attributes
    ):
        return False
    exact_labels = {"next", "next page", "siguiente", "pagina siguiente", "proxima", "proximo"}
    if text in exact_labels:
        return True
    if allow_arrows and text in {"›", "»", ">"}:
        return True
    return bool(_NEXT_LABEL_RE.search(folded_attributes))


def _pagination_containers(soup: BeautifulSoup) -> list[Any]:
    return soup.select(
        'nav[aria-label*="pagin" i], nav[aria-label*="page" i], '
        '[class*="pagination"], [class*="pager"], [id*="pagination"], '
        '[id*="pager"], [data-pagination], [role="navigation"]'
    )


def _embedded_pagination_values(html: str) -> tuple[list[str], int | None, int | None]:
    """Read pagination URLs/metadata that the page embeds in JSON.

    Only values explicitly present under pagination-like keys are accepted.
    Numeric page values are metadata only; they are never converted into a URL.
    """
    next_urls: list[str] = []
    current_page: int | None = None
    total_pages: int | None = None
    soup = BeautifulSoup(html, "html.parser")

    def walk(value: Any, key: str = "") -> None:
        nonlocal current_page, total_pages
        compact = _compact_key(key)
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                walk(child_value, str(child_key))
            return
        if isinstance(value, list):
            for child_value in value:
                walk(child_value, key)
            return
        if compact in _NEXT_KEY_NAMES and _looks_like_url(value):
            next_urls.append(str(value).strip())
        elif compact in _CURRENT_PAGE_KEY_NAMES and isinstance(value, int) and not isinstance(value, bool):
            current_page = value
        elif compact in _TOTAL_PAGE_KEY_NAMES and isinstance(value, int) and not isinstance(value, bool):
            total_pages = value

    candidates: list[str] = []
    for script in soup.find_all("script"):
        raw = script.string or script.get_text()
        if not raw or not raw.strip():
            continue
        candidate = raw.strip()
        candidates.append(candidate)
        for encoded in re.findall(r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)', candidate, re.S):
            try:
                candidates.append(str(json.loads(encoded)))
            except (TypeError, ValueError):
                continue

    for candidate in candidates:
        if candidate.startswith(("{", "[")):
            try:
                walk(json.loads(candidate))
            except (TypeError, ValueError):
                pass
        for metadata in re.findall(r'"metadata"\s*:\s*\{([^{}]*)\}', candidate, re.I):
            current_match = re.search(r'"page"\s*:\s*(\d+)', metadata, re.I)
            total_match = re.search(r'"totalPages"\s*:\s*(\d+)', metadata, re.I)
            if current_match:
                current_page = int(current_match.group(1))
            if total_match:
                total_pages = int(total_match.group(1))
        for next_value in re.findall(
            r'"(?:nextUrl|next_url|nextHref|nextLink)"\s*:\s*"([^"\\]+)', candidate, re.I
        ):
            if _looks_like_url(next_value):
                next_urls.append(next_value)
    return next_urls, current_page, total_pages


def _pagination_metadata(soup: BeautifulSoup, html: str) -> tuple[int | None, int | None, bool]:
    containers = _pagination_containers(soup)
    current_page: int | None = None
    total_pages: int | None = None
    disabled_next = False

    for container in containers:
        for node in [container, *container.find_all(True)]:
            for attribute in ("data-current-page", "data-page-current", "aria-current"):
                value = str(node.get(attribute) or "")
                match = re.fullmatch(r"\s*(\d+)\s*", value)
                if match:
                    current_page = int(match.group(1))
            for attribute in ("data-total-pages", "data-page-count", "data-total", "aria-setsize"):
                value = str(node.get(attribute) or "")
                match = re.fullmatch(r"\s*(\d+)\s*", value)
                if match:
                    total_pages = int(match.group(1))
            text = node.get_text(" ", strip=True)
            if current_page is None and node.get("aria-current") == "page":
                match = re.search(r"\b(\d+)\b", text)
                if match:
                    current_page = int(match.group(1))
            if _node_is_next_control(node, allow_arrows=True) and _node_is_disabled(node):
                disabled_next = True

        if current_page is None:
            current = container.select_one('[aria-current="page"], .active, .current')
            if current:
                match = re.search(r"\b(\d+)\b", current.get_text(" ", strip=True))
                if match:
                    current_page = int(match.group(1))

    _, embedded_current, embedded_total = _embedded_pagination_values(html)
    if current_page is None:
        current_page = embedded_current
    if total_pages is None:
        total_pages = embedded_total
    return current_page, total_pages, disabled_next


def _pagination_state(html: str, page_url: str) -> tuple[str | None, bool, str]:
    """Read only explicit pagination URLs and terminal state from Yapo HTML.

    This function deliberately never manufactures ``?page=2``/``?o=2`` URLs.
    If the document exposes only a numeric page count without a next URL, the
    caller must stop as incomplete because advancing would be an assumption.
    """
    soup = BeautifulSoup(html, "html.parser")

    next_nodes = soup.select('link[rel~="next"], a[rel~="next"]')
    for node in next_nodes:
        if not _node_is_disabled(node):
            next_url = _explicit_pagination_url(node, page_url)
            if next_url:
                return next_url, False, "next_link"

    containers = _pagination_containers(soup)
    next_control_without_url = False
    for container in containers:
        for node in container.find_all(["a", "button"]):
            if _node_is_disabled(node):
                continue
            if _node_is_next_control(node, allow_arrows=True):
                next_control_without_url = True
                next_url = _explicit_pagination_url(node, page_url)
                if next_url:
                    return next_url, False, "next_control"

    # Some server-rendered variants omit a pagination wrapper but still expose
    # a semantic next link. Arrow-only controls are intentionally restricted to
    # the pagination containers above to avoid mistaking unrelated ``>`` links.
    for node in soup.find_all(["a", "button"]):
        if _node_is_disabled(node):
            continue
        if _node_is_next_control(node):
            next_control_without_url = True
            next_url = _explicit_pagination_url(node, page_url)
            if next_url:
                return next_url, False, "next_label"

    # A framework may expose the next URL through a data-* attribute on a
    # non-link element. The attribute itself must contain the URL; a numeric
    # ``data-next-page=2`` is not enough to synthesize a request.
    for node in soup.find_all(True):
        if any(node.has_attr(attribute) for attribute in _PAGINATION_URL_ATTRIBUTES[1:]):
            label = _node_label(node)
            if _NEXT_LABEL_RE.search(label) or any(
                str(attribute).lower().startswith("data-next")
                for attribute in node.attrs
            ):
                next_url = _explicit_pagination_url(node, page_url)
                if next_url:
                    return next_url, False, "next_data_attribute"

    embedded_next_urls, _, _ = _embedded_pagination_values(html)
    if embedded_next_urls:
        return _normalize_url(urljoin(page_url, embedded_next_urls[0])), False, "embedded_next_url"

    current_page, total_pages, disabled_next = _pagination_metadata(soup, html)
    for container in containers:
        last_links = container.select(
            'a[rel~="last"][href], a[aria-label*="last" i][href], '
            'a[title*="last" i][href], a[class*=last][href]'
        )
        if current_page is not None:
            for node in last_links:
                last_url = _explicit_pagination_url(node, page_url)
                if last_url == _normalize_url(page_url):
                    return None, True, "explicit_last_page_link_matches_current"
    if current_page is not None and total_pages is not None and current_page == total_pages:
        return None, True, "explicit_total_pages_reached"
    if disabled_next:
        return None, True, "explicit_disabled_next_control"
    if next_control_without_url:
        return None, False, "pagination_control_without_explicit_url"
    if containers:
        return None, False, "pagination_end_not_explicitly_verified"
    text = soup.get_text(" ", strip=True).lower()
    empty_markers = ("no se encontraron resultados", "no hay resultados", "sin resultados", "no results found")
    has_listings = bool(_extract_listing_urls(html, page_url)[0])
    if not has_listings and any(marker in text for marker in empty_markers):
        return None, True, "explicit_empty_results"
    return None, False, "pagination_metadata_missing"


_YAPO_PAGINATION_NAV_SELECTOR = 'nav[aria-label*="pagin" i]'
_YAPO_NEXT_BUTTON_SELECTOR = (
    f'{_YAPO_PAGINATION_NAV_SELECTOR} button[aria-label*="siguiente" i], '
    f'{_YAPO_PAGINATION_NAV_SELECTOR} button[aria-label="next" i], '
    f'{_YAPO_PAGINATION_NAV_SELECTOR} button[aria-label*="next page" i]'
)


def _has_client_side_pagination(html: str) -> bool:
    """Return true only for an enabled next button inside Yapo's pager nav."""
    soup = BeautifulSoup(html, "html.parser")
    for nav in soup.select(_YAPO_PAGINATION_NAV_SELECTOR):
        for button in nav.find_all("button"):
            if _node_is_disabled(button):
                continue
            if _node_is_next_control(button):
                return True
    return False


def _playwright_proxy_config(proxy_url: str) -> dict[str, str]:
    parsed = urlparse(proxy_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RuntimeError("YAPO_PROXY_INVALID: FlashProxy no tiene un endpoint compatible.")
    server = f"{parsed.scheme}://{parsed.hostname}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
    result = {"server": server}
    if parsed.username is not None:
        result["username"] = unquote(parsed.username)
    if parsed.password is not None:
        result["password"] = unquote(parsed.password)
    return result


def _challenge_reason_from_response(
    status_code: int, response_headers: dict[str, Any], body: bytes = b"", *, url: str = "",
) -> str:
    if status_code in {401, 403, 407, 429, 451}:
        return f"HTTP_{status_code}"
    normalized_headers = {
        str(key or "").strip().lower(): str(value or "").strip().lower()
        for key, value in (response_headers or {}).items()
    }
    if normalized_headers.get("cf-mitigated") == "challenge":
        return "CF_MITIGATED_CHALLENGE"
    content_type = normalized_headers.get("content-type", "")
    if status_code == 200 and body and (
        "text/html" in content_type or body.lstrip().lower().startswith((b"<!doctype html", b"<html"))
    ):
        try:
            validation = validate_html_for_url(body.decode("utf-8", errors="replace"), url)
        except Exception:
            return ""
        if validation.get("status") == "BLOCKED":
            return "HTTP_200_CHALLENGE"
    return ""


class _CentralizedYapoClientPagination:
    """Async Playwright bridge with shared request pacing and global stop.

    The public discovery loop stays synchronous for compatibility, while the
    browser owns an async loop on a dedicated thread. This lets route handlers
    await the shared limiter without blocking Playwright's response events.
    """

    def __init__(
        self,
        page_url: str,
        page_html: str,
        config: AppConfig,
        proxy_manager: ProxyManager,
        request_controller: ProxyRequestController,
    ) -> None:
        proxy = proxy_manager.next_proxy() if proxy_manager.has_proxies() else None
        if proxy is None:
            raise RuntimeError("YAPO_PROXY_REQUIRED: la paginación JavaScript exige FlashProxy.")
        self._start_url = _normalize_url(page_url)
        self._initial_html = page_html
        self._config = config
        self._request_controller = request_controller
        self.proxy_provider = proxy.provider
        self._request_events: list[dict[str, str]] = []
        self._initial_html_served = False
        self._timeout_ms = max(10, int(config.request_timeout_seconds)) * 1000
        self._pending_leases: dict[tuple[str, str, str], deque[Any]] = defaultdict(deque)
        self._lease_lock = threading.Lock()
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._run_loop, name="yapo-playwright-loop", daemon=True
        )
        self._loop_thread.start()
        try:
            self._call(self._async_start(proxy.url))
        except Exception as exc:
            self._stop_loop()
            if isinstance(exc, RuntimeError) and str(exc).startswith("YAPO_"):
                raise
            raise RuntimeError(f"YAPO_PAGINATION_BROWSER_INIT_FAILED: {type(exc).__name__}.") from None

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()
        pending = asyncio.all_tasks(self._loop)
        for task in pending:
            task.cancel()
        if pending:
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        self._loop.close()

    def _call(self, coroutine: Any) -> Any:
        if not self._loop.is_running():
            raise RuntimeError("YAPO_PLAYWRIGHT_LOOP_CLOSED")
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return future.result(timeout=max(30.0, self._timeout_ms / 1000 + 15.0))

    def _stop_loop(self) -> None:
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop_thread.join(timeout=10)

    async def _async_start(self, proxy_url: str) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover - Windows runtime dependency
            raise RuntimeError("YAPO_PLAYWRIGHT_REQUIRED: instale Playwright.") from exc
        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(
                headless=True,
                channel="chrome",
                proxy=_playwright_proxy_config(proxy_url),
            )
            self._context = await self._browser.new_context(
                user_agent=self._config.user_agent,
                locale="es-CL",
                java_script_enabled=True,
                # Service-worker traffic is otherwise outside Playwright's
                # normal route interception and could bypass the shared gate.
                service_workers="block",
            )
            self._page = await self._context.new_page()
            self._page.on("request", self._record_request)
            self._page.on("response", self._schedule_response_completion)
            self._page.on("requestfailed", self._record_request_failure)
            await self._page.route("**/*", self._route_request)
            await self._page.goto(
                self._start_url,
                wait_until="domcontentloaded",
                timeout=self._timeout_ms,
            )
            await self._page.locator(_YAPO_PAGINATION_NAV_SELECTOR).first.wait_for(
                state="attached", timeout=self._timeout_ms
            )
            await self._wait_for_network_quiet()
            if self._request_controller.stopped:
                raise ProxyRequestsStopped(self._request_controller.stop_reason)
            if await self._current_page_number() != 1:
                raise RuntimeError("YAPO_PAGINATION_INITIAL_PAGE_MISMATCH")
        except Exception:
            await self._async_close()
            raise

    @staticmethod
    def _request_key(request: Any) -> tuple[str, str, str]:
        return (
            str(getattr(request, "url", "") or ""),
            str(getattr(request, "method", "GET") or "GET").upper(),
            str(getattr(request, "resource_type", "") or ""),
        )

    def _take_lease(self, request: Any) -> Any | None:
        key = self._request_key(request)
        with self._lease_lock:
            queue = self._pending_leases.get(key)
            if not queue:
                return None
            lease = queue.popleft()
            if not queue:
                self._pending_leases.pop(key, None)
            return lease

    async def _route_request(self, route: Any) -> None:
        request = route.request
        parsed = urlparse(request.url)
        host = (parsed.hostname or "").lower()
        if host != "yapo.cl" and not host.endswith(".yapo.cl"):
            self._request_controller.record_local_block(
                "playwright", request.url, reason="third_party_resource",
                resource_type=request.resource_type, worker="yapo-playwright",
            )
            await route.abort()
            return
        if request.resource_type in {"image", "media", "font"}:
            self._request_controller.record_local_block(
                "playwright", request.url, reason="nonessential_resource",
                resource_type=request.resource_type, worker="yapo-playwright",
            )
            await route.abort()
            return
        if (
            not self._initial_html_served
            and request.is_navigation_request()
            and _same_yapo_page_url(request.url, self._start_url)
        ):
            self._initial_html_served = True
            self._request_controller.record_local_fulfillment(
                "playwright", request.url, reason="local_initial_html",
                resource_type=request.resource_type, worker="yapo-playwright",
            )
            await route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=self._initial_html,
            )
            return
        try:
            lease = await self._request_controller.acquire_async(
                "playwright_proxy", request.url,
                method=request.method,
                resource_type=request.resource_type,
                worker="yapo-playwright",
                request_bytes=len(getattr(request, "post_data_buffer", b"") or b""),
            )
        except ProxyRequestsStopped:
            await route.abort()
            return
        key = self._request_key(request)
        with self._lease_lock:
            self._pending_leases[key].append(lease)
        try:
            self._request_controller.mark_transport_handoff(
                lease, transport="playwright.route.continue",
            )
            await route.continue_()
        except Exception as exc:
            failed_lease = self._take_lease(request)
            if failed_lease is not None:
                self._request_controller.complete(
                    failed_lease, error_type=type(exc).__name__
                )
            try:
                await route.abort()
            except Exception:
                pass

    def _record_request(self, request: Any) -> None:
        parsed = urlparse(request.url)
        host = (parsed.hostname or "").lower()
        if host == "yapo.cl" or host.endswith(".yapo.cl"):
            self._request_events.append({
                "method": request.method,
                "url": _normalize_url(request.url),
                "resource_type": request.resource_type,
            })
            self._request_controller.record_playwright_internal(
                request.url, method=request.method, resource_type=request.resource_type
            )

    def _schedule_response_completion(self, response: Any) -> None:
        # Detect status/header denials inside Playwright's response callback,
        # before the next route event can obtain a shared permit.
        try:
            reason = _challenge_reason_from_response(
                int(response.status), response.headers or {},
            )
            if reason:
                self._request_controller.stop(
                    reason, source="playwright_proxy", url=str(response.url or ""),
                )
        except Exception:
            # Full completion still records any details available. The response
            # event handler must never raise into Playwright's internal loop.
            pass
        asyncio.create_task(self._complete_response(response))

    async def _complete_response(self, response: Any) -> None:
        lease = self._take_lease(response.request)
        if lease is None:
            return
        body_size: int | None = None
        error_type = ""
        status_code = int(response.status)
        response_headers = response.headers or {}
        immediate_reason = _challenge_reason_from_response(status_code, response_headers)
        denial_reason = immediate_reason
        if immediate_reason:
            # Stop as soon as response headers arrive, before awaiting a body
            # or letting another route consume a permit.
            self._request_controller.stop(
                immediate_reason, source=lease.source, url=lease.url,
            )
        try:
            await response.finished()
            body = await response.body()
            body_size = len(body)
            if not immediate_reason:
                body_reason = _challenge_reason_from_response(status_code, response_headers, body, url=str(response.url or ""))
                if body_reason:
                    denial_reason = body_reason
                    self._request_controller.stop(body_reason, source=lease.source, url=lease.url)
        except Exception as exc:
            error_type = type(exc).__name__
        self._request_controller.complete(
            lease,
            status_code=status_code,
            response_headers=response_headers,
            response_bytes=body_size,
            error_type=error_type,
            denial_reason=denial_reason,
        )

    def _record_request_failure(self, request: Any) -> None:
        lease = self._take_lease(request)
        if lease is not None:
            self._request_controller.complete(
                lease, error_type="PlaywrightRequestFailed"
            )

    async def _current_page_number(self) -> int | None:
        current = self._page.locator(
            f'{_YAPO_PAGINATION_NAV_SELECTOR} [aria-current="page"]'
        ).first
        if await current.count() == 0:
            return None
        label = await current.get_attribute("aria-label") or await current.inner_text()
        match = re.search(r"\d+", label or "")
        return int(match.group(0)) if match else None

    async def _wait_for_network_quiet(self) -> None:
        try:
            await self._page.wait_for_load_state("networkidle", timeout=5_000)
        except Exception:
            pass

    async def _async_advance(self, expected_page: int) -> dict[str, Any]:
        if self._request_controller.stopped:
            raise ProxyRequestsStopped(self._request_controller.stop_reason)
        button = self._page.locator(_YAPO_NEXT_BUTTON_SELECTOR).first
        if await button.count() == 0:
            return {"terminal": False, "evidence": "client_next_button_missing"}
        if await button.is_disabled() or (await button.get_attribute("aria-disabled") or "").lower() == "true":
            return {"terminal": True, "evidence": "explicit_disabled_next_control"}
        previous_page = await self._current_page_number()
        if previous_page is None or expected_page != previous_page + 1:
            raise RuntimeError("YAPO_PAGINATION_CURRENT_PAGE_UNVERIFIED")
        previous_html = await self._page.content()
        previous_records, _, _ = _extract_listing_urls_detailed(previous_html, self._page.url)
        previous_ids = {item["url"] for item in previous_records}
        request_offset = len(self._request_events)
        try:
            await button.click(timeout=self._timeout_ms)
            await self._page.wait_for_function(
                """expected => {
                    const nav = document.querySelector('nav[aria-label*="pagin" i]');
                    const current = nav && nav.querySelector('[aria-current="page"]');
                    if (!current) return false;
                    const label = current.getAttribute('aria-label') || current.textContent || '';
                    const match = label.match(/\\d+/);
                    return match && Number(match[0]) === expected;
                }""",
                arg=expected_page,
                timeout=self._timeout_ms,
            )
            await self._wait_for_network_quiet()
        except Exception as exc:
            if self._request_controller.stopped:
                raise ProxyRequestsStopped(self._request_controller.stop_reason) from None
            raise RuntimeError(f"YAPO_PAGINATION_CLICK_FAILED: {type(exc).__name__}.") from None
        html = await self._page.content()
        current_page = await self._current_page_number()
        if current_page != expected_page:
            raise RuntimeError("YAPO_PAGINATION_PAGE_NUMBER_MISMATCH")
        records, _, _ = _extract_listing_urls_detailed(html, self._page.url)
        if not records or {item["url"] for item in records} == previous_ids:
            raise RuntimeError("YAPO_PAGINATION_LISTINGS_DID_NOT_CHANGE")
        observed = self._request_events[request_offset:]
        return {
            "terminal": False,
            "evidence": "client_side_button_click",
            "url": _normalize_url(self._page.url),
            "html": html,
            "request_urls": [
                {"method": item["method"], "url": item["url"]}
                for item in observed
                if item["resource_type"] in {"document", "fetch", "xhr"}
            ][:10],
            "page_number": current_page,
        }

    def advance(self, expected_page: int) -> dict[str, Any]:
        return self._call(self._async_advance(expected_page))

    async def _async_close(self) -> None:
        browser = getattr(self, "_browser", None)
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
            self._browser = None
        playwright = getattr(self, "_playwright", None)
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
            self._playwright = None
        self._release_pending_leases()

    def _release_pending_leases(self) -> None:
        """Return every route permit even if browser shutdown skips callbacks."""
        with self._lease_lock:
            leases = [lease for queue in self._pending_leases.values() for lease in queue]
            self._pending_leases.clear()
        for lease in leases:
            self._request_controller.complete(
                lease, error_type="playwright_closed_before_response",
            )

    def close(self) -> None:
        if self._loop.is_running():
            try:
                self._call(self._async_close())
            finally:
                self._release_pending_leases()
                self._stop_loop()
        else:
            self._release_pending_leases()


def discover_listing_urls(
    start_urls: list[str],
    max_pages: int | None = None,
    max_urls: int | None = None,
    until_end: bool = True,
    batch_id: str | None = None,
    target_communes: list[str] | None = None,
    report: dict[str, Any] | None = None,
    config: AppConfig | None = None,
    proxy_manager: ProxyManager | None = None,
    request_controller: ProxyRequestController | None = None,
    page_filter_validator: Callable[[str, str], dict[str, Any]] | None = None,
    force_refresh: bool = False,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    discovery_callback: Callable[[dict[str, Any]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[dict]:
    config = config or AppConfig()
    config.ensure_layout()
    proxy_manager = proxy_manager or ProxyManager.from_config(config)
    request_controller = request_controller or ProxyRequestController(
        min_interval_seconds=float(getattr(config, "yapo_proxy_min_interval_seconds", 5.0)),
        max_in_flight=int(getattr(config, "yapo_proxy_max_in_flight", 1)),
    )
    batch_id = batch_id or config.generate_batch_id()
    discovered: list[dict] = []
    seen_urls: set[str] = set()
    target_norm = {_norm_commune(value) for value in (target_communes or []) if value}
    report = report if report is not None else {}
    report.update({"pages": [], "pagination_complete": True, "pagination_cause": "", "errors": [], "proxy_requests": 0, "request_attempts": 0, "successful_downloads": 0, "cache_responses": 0, "pagination_requests": [], "selection_truncated": False, "selection_dropped_count": 0})

    def emit_page_progress(status: str = "") -> None:
        request_metrics = request_controller.snapshot()["metrics"]
        report["proxy_requests"] = request_metrics["responses_received"]
        report["request_attempts"] = request_metrics["request_attempts"]
        report["playwright_internal_events"] = request_metrics["playwright_internal_events"]
        if progress_callback is None:
            return
        page = report["pages"][-1] if report["pages"] else {}
        try:
            progress_callback({
                "phase": "discovery",
                "pages_visited": len(report["pages"]),
                "properties_discovered": len(discovered),
                "page_status": status or str(page.get("status") or ""),
                "errors": len(report.get("errors") or []),
            })
        except Exception:
            # Progress reporting must never change scraper behavior.
            pass

    if not start_urls:
        start_urls = build_default_start_urls(config)

    for scope_index, start_url in enumerate(start_urls, 1):
        current_url = _normalize_url(start_url)
        if urlparse(current_url).hostname not in {"www.yapo.cl", "yapo.cl"}:
            report["pagination_complete"] = False
            report["pagination_cause"] = "unauthorized_start_domain"
            report["errors"].append("unauthorized Yapo start domain")
            break
        page_number = 1
        visited_page_urls: set[str] = set()
        browser_navigator: _CentralizedYapoClientPagination | None = None
        pending_browser_page: dict[str, Any] | None = None
        try:
            while True:
                if request_controller.stopped:
                    report["pagination_complete"] = False
                    report["pagination_cause"] = "blocked_by_global_request_controller"
                    reason = request_controller.stop_reason or "GLOBAL_STOP"
                    if not any("YAPO_BLOCKED" in str(item).upper() for item in report["errors"]):
                        report["errors"].append(f"YAPO_BLOCKED: {reason}")
                    emit_page_progress("blocked")
                    break
                if should_stop is not None and should_stop():
                    report["pagination_complete"] = False
                    report["pagination_cause"] = "stopped_by_user"
                    report["stopped_by_user"] = True
                    emit_page_progress("stopped_by_user")
                    break
                if current_url in visited_page_urls and pending_browser_page is None:
                    report["pagination_complete"] = False
                    report["pagination_cause"] = "pagination_url_cycle"
                    break
                visited_page_urls.add(current_url)
                if max_pages is not None and page_number > max_pages:
                    report["pagination_complete"] = False
                    report["pagination_cause"] = "safety_max_pages_reached"
                    break
                if pending_browser_page is not None:
                    browser_page = pending_browser_page
                    pending_browser_page = None
                    cache_key_url = browser_page["url"]
                    if cache_key_url == current_url:
                        # The UI may paginate without changing location. This suffix
                        # is only a local cache identity; it is never requested.
                        cache_key_url = f"{current_url}#yapo-client-page={page_number}"
                    html_path = html_path_for_url(cache_key_url, config, batch_id=batch_id)
                    html_path.parent.mkdir(parents=True, exist_ok=True)
                    if not html_path.exists():
                        html_path.write_text(browser_page["html"], encoding="utf-8")
                    validation = validate_search_html(browser_page["html"])
                    download = DownloadResult(
                        url=browser_page["url"],
                        html=browser_page["html"],
                        status_code=200,
                        fetch_source="playwright_proxy",
                        html_path=html_path,
                        validation_status=validation["status"],
                        validation_reason=validation["reason"],
                        proxy_provider=getattr(browser_navigator, "proxy_provider", "generic"),
                    )
                else:
                    try:
                        if force_refresh:
                            download = download_html(current_url, config, proxy_manager, batch_id=batch_id, force_refresh=True, request_controller=request_controller)
                        else:
                            download = download_html(current_url, config, proxy_manager, batch_id=batch_id, request_controller=request_controller)
                    except Exception as exc:
                        message = str(exc)
                        report["pages"].append({"page_number": page_number, "url": current_url, "status": "blocked" if "BLOCKED" in message else "error", "listing_count": None, "duplicate_count": None, "error": message})
                        report["errors"].append(message)
                        report["pagination_complete"] = False
                        report["pagination_cause"] = "blocked_or_download_error"
                        emit_page_progress(str(report["pages"][-1]["status"]))
                        break
                if download.fetch_source == "cache":
                    report["cache_responses"] += 1
                elif download.fetch_source in {"requests_proxy", "playwright_proxy"}:
                    report["successful_downloads"] += 1
                validation = validate_search_html(download.html)
                if download.validation_status == "BLOCKED":
                    validation = {"status": "BLOCKED", "reason": download.validation_reason}
                if validation["status"] in {"INVALID", "BLOCKED", "LISTING_REMOVED"}:
                    if validation["status"] == "BLOCKED":
                        request_controller.stop(
                            "HTTP_200_CHALLENGE" if download.status_code in {None, 200} else f"HTTP_{download.status_code}",
                            source="discovery", url=current_url,
                        )
                    report["pages"].append({
                        "page_number": page_number,
                        "url": current_url,
                        "status": "blocked" if validation["status"] == "BLOCKED" else "invalid",
                        "http_status": download.status_code,
                        "listing_count": None,
                        "duplicate_count": None,
                        "validation": validation["status"],
                        "validation_reason": validation["reason"],
                    })
                    emit_page_progress(str(report["pages"][-1]["status"]))
                    if validation["status"] == "BLOCKED":
                        report["errors"].append("YAPO_BLOCKED: " + ("HTTP_200_CHALLENGE" if download.status_code in {None, 200} else f"HTTP_{download.status_code}"))
                    report["pagination_complete"] = False
                    report["pagination_cause"] = f"html_{validation['status'].lower()}"
                    break
                filter_validation: dict[str, Any] = {"verified": True, "reason": "not_requested"}
                if page_filter_validator is not None:
                    try:
                        filter_validation = page_filter_validator(current_url, download.html)
                    except Exception as exc:
                        filter_validation = {
                            "verified": False,
                            "reason": f"page_filter_validator_error:{type(exc).__name__}",
                        }
                    if not filter_validation.get("verified"):
                        report["pages"].append({
                            "page_number": page_number,
                            "url": current_url,
                            "status": "filter_unverified",
                            "http_status": download.status_code,
                            "listing_count": None,
                            "duplicate_count": None,
                            "validation": validation["status"],
                            "filter_validation": filter_validation,
                        })
                        emit_page_progress("filter_unverified")
                        report["pagination_complete"] = False
                        report["pagination_cause"] = "search_filter_verification_failed"
                        report["errors"].append(str(filter_validation.get("reason") or "search_filter_verification_failed"))
                        break
                page_records, anchors_total, page_duplicates = _extract_listing_urls_detailed(download.html, current_url)
                page_new = 0
                duplicate_count = page_duplicates
                for item in page_records:
                    url = item["url"]
                    if url in seen_urls:
                        duplicate_count += 1
                        continue
                    seen_urls.add(url)
                    discovery_record = dict(item)
                    if target_norm:
                        discovery_record["discovery_commune_evidence"] = _discovery_commune_evidence(
                            item.get("discovery_comuna", ""), target_norm
                        )
                    if max_urls is not None and len(discovered) >= max_urls:
                        report["selection_truncated"] = True
                        report["selection_dropped_count"] += 1
                        continue
                    # Do not discard on card location. The detail page is the source
                    # used by the pilot to confirm the commune or leave it pending.
                    discovered_record = {
                        **discovery_record, "url": url, "source_search_url": start_url,
                        "source_page_url": current_url, "page_number": page_number,
                        "discovered_at": _utcnow(), "batch_id": batch_id,
                    }
                    # Durable checkpoint callback runs before the next network
                    # request, so an interruption cannot lose discovered URLs.
                    if discovery_callback is not None:
                        discovery_callback(discovered_record)
                    discovered.append(discovered_record)
                    page_new += 1
                report["pages"].append({"page_number": page_number, "url": current_url, "status": "complete" if page_records else "empty", "listing_count": len(page_records), "duplicate_count": duplicate_count, "new_count": page_new, "anchors_total": anchors_total, "filter_validation": filter_validation, "html_path": str(download.html_path), "selection_truncated": bool(report["selection_truncated"])})
                emit_page_progress(str(report["pages"][-1]["status"]))
                if progress_callback:
                    _, known_total, _ = _pagination_metadata(BeautifulSoup(download.html, "html.parser"), download.html)
                    progress_callback({
                        "phase": "discovery", "stage": "discovery",
                        "pages": len(report["pages"]), "pages_visited": len(report["pages"]),
                        "found": len(discovered), "properties_discovered": len(discovered),
                        "proxy_requests": report["proxy_requests"],
                        "scope_index": scope_index, "scope_count": len(start_urls),
                        "scope_page": page_number,
                        "scope_total": known_total if known_total and known_total >= page_number else None,
                    })
                next_url, terminal_verified, evidence = _pagination_state(download.html, current_url)
                report["pages"][-1]["pagination_evidence"] = evidence
                if next_url:
                    if urlparse(next_url).hostname not in {"www.yapo.cl", "yapo.cl"}:
                        report["pagination_complete"] = False
                        report["pagination_cause"] = "unauthorized_pagination_domain"
                        report["errors"].append("pagination link outside authorized Yapo domains")
                        break
                    if next_url in visited_page_urls:
                        report["pagination_complete"] = False
                        report["pagination_cause"] = "pagination_url_cycle"
                        break
                    current_url = next_url
                    page_number += 1
                    continue
                if terminal_verified:
                    report["pagination_cause"] = evidence
                    break
                if evidence == "pagination_control_without_explicit_url" and _has_client_side_pagination(download.html):
                    if max_pages is not None and page_number >= max_pages:
                        report["pagination_complete"] = False
                        report["pagination_cause"] = "safety_max_pages_reached"
                        break
                    try:
                        if browser_navigator is None:
                            browser_navigator = _CentralizedYapoClientPagination(
                                current_url,
                                download.html,
                                config,
                                proxy_manager,
                                request_controller,
                            )
                        browser_page = browser_navigator.advance(page_number + 1)
                    except Exception as exc:
                        report["pagination_complete"] = False
                        report["pagination_cause"] = "client_side_pagination_error"
                        report["errors"].append(str(exc))
                        break
                    if browser_page.get("terminal"):
                        report["pages"][-1]["pagination_evidence"] = browser_page.get("evidence", "explicit_disabled_next_control")
                        report["pagination_cause"] = str(browser_page.get("evidence") or "explicit_disabled_next_control")
                        break
                    if not browser_page.get("html") or browser_page.get("page_number") != page_number + 1:
                        report["pagination_complete"] = False
                        report["pagination_cause"] = str(browser_page.get("evidence") or "client_side_page_unverified")
                        break
                    browser_next_url = _normalize_url(str(browser_page.get("url") or current_url))
                    if urlparse(browser_next_url).hostname not in {"www.yapo.cl", "yapo.cl"}:
                        report["pagination_complete"] = False
                        report["pagination_cause"] = "unauthorized_pagination_domain"
                        report["errors"].append("client-side pagination left the authorized Yapo domain")
                        break
                    if browser_next_url != current_url and browser_next_url in visited_page_urls:
                        report["pagination_complete"] = False
                        report["pagination_cause"] = "pagination_url_cycle"
                        break
                    report["pages"][-1]["pagination_evidence"] = str(browser_page.get("evidence") or "client_side_button_click")
                    report["pages"][-1]["pagination_request_urls"] = browser_page.get("request_urls") or []
                    report["pagination_requests"].extend(browser_page.get("request_urls") or [])
                    current_url = browser_next_url
                    pending_browser_page = browser_page
                    page_number += 1
                    continue
                report["pagination_complete"] = False
                report["pagination_cause"] = evidence
                break
        finally:
            if browser_navigator is not None:
                browser_navigator.close()
        # Never start another commune after an incomplete or blocked scope.
        if not report["pagination_complete"]:
            break
    if not report["pagination_cause"]:
        report["pagination_cause"] = "verified_end"
    controller_snapshot = request_controller.snapshot()
    report["proxy_request_telemetry"] = controller_snapshot
    report["proxy_requests"] = controller_snapshot["metrics"]["responses_received"]
    report["request_attempts"] = controller_snapshot["metrics"]["request_attempts"]
    report["playwright_internal_events"] = controller_snapshot["metrics"]["playwright_internal_events"]
    report["requests_rejected_after_stop"] = controller_snapshot["metrics"]["requests_rejected_after_stop"]
    return discovered


if __name__ == "__main__":
    assert is_listing_detail_url("https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/atencion-familias/32588092")
    assert is_listing_detail_url("/bienes-raices-venta-de-propiedades-apartamentos/departamento-en-venta/32464287")
    assert not is_listing_detail_url("https://www.yapo.cl/searchresult/bienes-raices-venta-de-propiedades?regionslug=region-metropolitana")
    print("All tests passed.")
