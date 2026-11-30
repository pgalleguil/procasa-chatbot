"""Rate-limited, local cache for read-only checks of public property ads."""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import ipaddress
import json
import math
from pathlib import Path
import re
import sqlite3
import socket
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import urllib.robotparser

from chatbot.local_property_search import fold, normalized_price_clp, number

USER_AGENT = "PROCASA-LocalPropertyChecker/1.0 (+local, read-only)"
PORTALS = {
    "yapo": {"domains": ("yapo.cl",), "minimum_delay": 1.0},
    "toctoc": {"domains": ("toctoc.com",), "minimum_delay": 2.0},
    "chilepropiedades": {"domains": ("chilepropiedades.cl",), "minimum_delay": 2.0},
    "economicos": {"domains": ("economicos.cl",), "minimum_delay": 2.0},
    "procasa": {"domains": ("procasa.cl",), "minimum_delay": 2.0},
    "procasa_images": {"domains": ("prop360.cl", "procasa.cl"), "minimum_delay": 2.0},
}
STATUS_TTL = {
    "CURRENT": timedelta(hours=12), "REMOVED": timedelta(days=3), "EXPIRED": timedelta(days=3),
    "LINK_MODIFIED": timedelta(hours=6), "BLOCKED": timedelta(minutes=30),
    "CONNECTION_ERROR": timedelta(minutes=5), "PORTAL_ERROR": timedelta(minutes=10),
    "PENDING": timedelta(hours=12),
}
MAX_PAGE_BYTES = 800_000
PRICE_PATTERN = re.compile(r"(?<!\w)(UF|CLP)\s*\$?\s*([\d.]+(?:,\d{1,2})?)|\$\s*([\d.]+)", re.I)
REMOVED_MARKERS = (
    "publicacion ya no esta disponible", "publicación ya no está disponible",
    "anuncio ya no esta disponible", "anuncio ya no está disponible",
    "publicacion eliminada", "publicación eliminada", "aviso eliminado",
    "propiedad no disponible", "esta propiedad ya no esta disponible",
    "esta propiedad ya no está disponible", "listing has been removed",
    "listing is no longer available", "page not found",
    "publicacion no encontrada", "publicación no encontrada",
)
EXPIRED_MARKERS = (
    "aviso expirado", "aviso expirada", "publicacion expirada", "publicación expirada",
    "publicacion vencida", "publicación vencida", "listing has expired", "ad has expired",
)
BLOCK_MARKERS = (
    "captcha", "cloudflare", "access denied", "verify you are human",
    "verifica que eres humano", "acceso denegado", "checking your browser",
    "enable javascript and cookies", "unusual traffic",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_datetime(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _portal_for(row: dict) -> str:
    source = fold(row.get("source_portal"))
    if source in PORTALS:
        return source
    if fold(row.get("source_type")) == "procasa":
        return "procasa"
    return source or "unclassified"


def _matches_domain(host: str | None, domains: tuple[str, ...]) -> bool:
    host = (host or "").casefold().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _stable_ad_id(url: str, portal: str) -> str | None:
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if portal == "yapo":
        match = re.search(r"/([0-9]{5,})$", path)
        return match.group(1) if match else None
    if portal == "chilepropiedades":
        match = re.search(r"/([0-9]{5,})$", path)
        return match.group(1) if match else None
    if portal == "toctoc":
        match = re.search(r"/(?:b_)?([a-f0-9]{32,64})$", path, re.I)
        return match.group(1).casefold() if match else None
    if portal == "economicos":
        match = re.search(r"cod([A-Z0-9-]{6,})", path, re.I)
        return match.group(1).upper() if match else None
    if portal == "procasa":
        match = re.fullmatch(r"/([A-Za-z0-9-]{3,})", path)
        return match.group(1) if match else None
    return None


def _safe_url(url: str, portal: str) -> bool:
    try:
        parsed = urlsplit(url)
        domains = PORTALS.get(portal, {}).get("domains", ())
        return (parsed.scheme.casefold() == "https" and parsed.username is None
                and parsed.password is None and parsed.port in (None, 443)
                and _matches_domain(parsed.hostname, domains))
    except ValueError:
        return False


class _PageData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.canonical: list[str] = []
        self.og_url: list[str] = []
        self.images: list[str] = []
        self.title_parts: list[str] = []
        self._in_title = False
        self.text: list[str] = []
        self.meta: list[tuple[str, str]] = []
        self.jsonld: list[str] = []
        self._in_jsonld = False
        self._current_jsonld: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).casefold(): v or "" for k, v in attrs}
        tag = tag.casefold()
        if tag == "link" and "canonical" in attrs.get("rel", "").casefold().split():
            self.canonical.append(attrs.get("href", ""))
        elif tag == "meta":
            key = attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or ""
            value = attrs.get("content") or attrs.get("value") or ""
            if key and value:
                self.meta.append((key.casefold(), value))
            if key.casefold() == "og:url" and value:
                self.og_url.append(value)
        elif tag == "img":
            value = attrs.get("src") or attrs.get("data-src") or ""
            if value:
                self.images.append(value)
        elif tag == "title":
            self._in_title = True
        elif tag == "script" and attrs.get("type", "").split(";")[0].strip().casefold() == "application/ld+json":
            self._in_jsonld = True
            self._current_jsonld = []

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self.jsonld.append("".join(self._current_jsonld))
            self._current_jsonld = []
            self._in_jsonld = False

    def handle_data(self, data):
        if len(self.text) < 1500:
            self.text.append(data[:1000])
        if self._in_title:
            self.title_parts.append(data)
        if self._in_jsonld and sum(map(len, self._current_jsonld)) < 500_000:
            self._current_jsonld.append(data)


def _structured_offers(value):
    if isinstance(value, dict):
        offers = value.get("offers")
        if isinstance(offers, list):
            for offer in offers:
                yield from _structured_offers(offer)
        elif isinstance(offers, dict):
            yield from _structured_offers(offers)
        amount = value.get("price") or value.get("lowPrice")
        currency = value.get("priceCurrency") or value.get("currency")
        if amount is not None and currency:
            yield amount, currency
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _structured_offers(child)
    elif isinstance(value, list):
        for child in value:
            yield from _structured_offers(child)


def _parse_price_number(value):
    """Parse portal amounts without turning JSON decimals into extra zeros."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        return result if math.isfinite(result) and result > 0 else None
    raw = str(value).strip().replace("\u00a0", " ").replace(" ", "")
    if not raw:
        return None
    # Chilean pages normally use dots for thousands and comma for decimals.
    if "," in raw:
        if "." in raw:
            raw = raw.replace(".", "").replace(",", ".")
        elif re.search(r",\d{1,2}$", raw):
            raw = raw.replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif raw.count(".") > 1:
        raw = raw.replace(".", "")
    elif "." in raw:
        left, right = raw.rsplit(".", 1)
        if len(right) == 3 and left.isdigit():
            raw = left + right
    try:
        result = float(raw)
    except ValueError:
        return None
    return result if math.isfinite(result) and result > 0 else None


def _price_observation(page: _PageData):
    for key, value in page.meta:
        if key in {"product:price:amount", "og:price:amount", "price", "itemprop-price"}:
            currencies = [v for k, v in page.meta if k in {"product:price:currency", "og:price:currency", "pricecurrency"}]
            if currencies:
                amount = _parse_price_number(value)
                currency = str(currencies[0]).upper()
                if amount and currency in {"CLP", "UF"}:
                    return amount, currency
    for raw in page.jsonld:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for amount, currency in _structured_offers(data):
            try:
                number_value = _parse_price_number(amount)
                currency = str(currency).upper()
                if number_value and currency in {"CLP", "UF"}:
                    return number_value, currency
            except (ValueError, TypeError):
                continue
    text = " ".join(page.text)
    for match in PRICE_PATTERN.finditer(text):
        currency = (match.group(1) or "CLP").upper()
        raw = match.group(2) or match.group(3)
        try:
            amount = _parse_price_number(raw)
            if amount:
                return amount, currency
        except (TypeError, ValueError):
            continue
    return None, None


class _PortalRedirectHandler(HTTPRedirectHandler):
    def __init__(self, portal, *, require_public_dns=False):
        super().__init__()
        self.portal = portal
        self.require_public_dns = require_public_dns

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _safe_url(newurl, self.portal):
            raise URLError("redirect_outside_source_domain")
        if self.require_public_dns and not _public_dns_destination(urlsplit(newurl).hostname or ""):
            raise URLError("redirect_to_non_public_address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _public_dns_destination(host: str) -> bool:
    """Fail closed if a trusted media host resolves to any non-public address."""
    try:
        values = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        addresses = {ipaddress.ip_address(item[4][0]) for item in values}
    except (OSError, ValueError):
        return False
    return bool(addresses) and all(address.is_global for address in addresses)


class LocalAnnouncementVerifier:
    """Checks the top ads on demand and persists every outcome in local SQLite."""

    def __init__(self, path: Path, *, timeout: float = 5.0, current_ttl_hours: float = 12):
        self.path = Path(path)
        self.timeout = max(1.0, min(float(timeout), 12.0))
        self.current_ttl = timedelta(hours=max(1.0, min(float(current_ttl_hours), 24 * 30)))
        self._lock = threading.RLock()
        self._policy_memory: dict[str, tuple[str, float, urllib.robotparser.RobotFileParser | None]] = {}
        self._last_request: dict[str, float] = {}
        self._init_db()

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=15)
        db.execute("PRAGMA busy_timeout=15000")
        return db

    def _init_db(self):
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS ad_verification (
                listing_key TEXT PRIMARY KEY, source_portal TEXT NOT NULL, requested_url TEXT,
                final_url TEXT, status TEXT NOT NULL, checked_at TEXT NOT NULL,
                http_status INTEGER, detail TEXT NOT NULL, identity_verified INTEGER NOT NULL DEFAULT 0,
                price_value REAL, price_currency TEXT, price_status TEXT NOT NULL,
                photos_json TEXT NOT NULL DEFAULT '[]')""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_ad_verification_portal_checked ON ad_verification(source_portal, checked_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS portal_robots (
                host TEXT PRIMARY KEY, checked_at TEXT NOT NULL, status TEXT NOT NULL,
                body TEXT, crawl_delay REAL)""")

    @staticmethod
    def _dict(row):
        if row is None:
            return None
        names = ("listing_key", "source_portal", "requested_url", "final_url", "status", "checked_at",
                 "http_status", "detail", "identity_verified", "price_value", "price_currency", "price_status", "photos_json")
        result = dict(zip(names, row))
        result["identity_verified"] = bool(result["identity_verified"])
        try:
            result["photos"] = json.loads(result.pop("photos_json") or "[]")
        except ValueError:
            result["photos"] = []
            result.pop("photos_json", None)
        return result

    def _cached(self, listing_key: str):
        with self._connect() as db:
            row = db.execute("SELECT listing_key,source_portal,requested_url,final_url,status,checked_at,http_status,detail,identity_verified,price_value,price_currency,price_status,photos_json FROM ad_verification WHERE listing_key=?", (listing_key,)).fetchone()
        return self._dict(row)

    def _fresh(self, cached, url: str) -> bool:
        if not cached or cached["requested_url"] != url:
            return False
        checked = _parse_datetime(cached.get("checked_at"))
        ttl = self.current_ttl if cached["status"] in {"CURRENT", "LINK_MODIFIED"} else STATUS_TTL.get(cached["status"], STATUS_TTL["PENDING"])
        return bool(checked and _utc_now() - checked <= ttl)

    def cached_status(self, row: dict):
        """Return only a fresh saved public status; never perform network I/O."""
        key = str(row.get("listing_key") or "")
        url = str(row.get("canonical_url") or "")
        portal = _portal_for(row)
        cached = self._cached(key) if key else None
        if cached and self._fresh(cached, url):
            return cached
        return {"source_portal": portal, "requested_url": url, "final_url": None,
                "status": "PENDING", "checked_at": None,
                "http_status": None, "detail": "PUBLIC_PAGE_NOT_CHECKED_DURING_INTERNAL_SEARCH",
                "identity_verified": False, "price_value": None, "price_currency": None,
                "price_status": "PRICE_PENDING", "photos": []}

    def _robots(self, host: str, portal: str):
        now = time.monotonic()
        cached_memory = self._policy_memory.get(host)
        if cached_memory and now - cached_memory[1] < 3600:
            return cached_memory[0], cached_memory[2]
        db_cached = None
        with self._connect() as db:
            row = db.execute("SELECT checked_at,status,body,crawl_delay FROM portal_robots WHERE host=?", (host,)).fetchone()
            if row and _parse_datetime(row[0]) and _utc_now() - _parse_datetime(row[0]) < timedelta(hours=24):
                db_cached = row
        if db_cached:
            parser = None
            if db_cached[2] is not None:
                parser = urllib.robotparser.RobotFileParser(f"https://{host}/robots.txt")
                parser.parse(db_cached[2].splitlines())
            value = (db_cached[1], parser)
            self._policy_memory[host] = (value[0], now, value[1])
            return value
        url = f"https://{host}/robots.txt"
        try:
            req = Request(url, headers={"User-Agent": USER_AGENT})
            with build_opener().open(req, timeout=self.timeout) as response:
                body = response.read(200_000).decode("utf-8-sig", "replace")
                if response.status >= 400:
                    status, parser, delay = "POLICY_UNAVAILABLE", None, None
                else:
                    parser = urllib.robotparser.RobotFileParser(url)
                    parser.parse(body.splitlines())
                    status, delay = "OK", parser.crawl_delay(USER_AGENT) or parser.crawl_delay("*")
        except HTTPError as exc:
            body, parser, delay = "", None, None
            if exc.code in {401, 403, 429}:
                status = "POLICY_BLOCKED"
            elif exc.code >= 500:
                status = "POLICY_PORTAL_ERROR"
            else:
                status = "POLICY_UNAVAILABLE"
        except Exception:
            body, parser, delay, status = "", None, None, "POLICY_CONNECTION_ERROR"
        with self._connect() as db:
            db.execute("INSERT INTO portal_robots(host,checked_at,status,body,crawl_delay) VALUES(?,?,?,?,?) "
                       "ON CONFLICT(host) DO UPDATE SET checked_at=excluded.checked_at,status=excluded.status,body=excluded.body,crawl_delay=excluded.crawl_delay",
                       (host, _utc_now().isoformat(), status, body if status == "OK" else None, delay))
        self._policy_memory[host] = (status, now, parser)
        return status, parser

    def _policy_allows(self, url: str, portal: str):
        host = urlsplit(url).hostname or ""
        status, parser = self._robots(host, portal)
        if status != "OK" or parser is None:
            return False, "ROBOTS_" + status, PORTALS[portal]["minimum_delay"]
        if not parser.can_fetch(USER_AGENT, url):
            return False, "ROBOTS_DISALLOWED", PORTALS[portal]["minimum_delay"]
        delay = parser.crawl_delay(USER_AGENT) or parser.crawl_delay("*") or PORTALS[portal]["minimum_delay"]
        return True, "ROBOTS_ALLOWED", max(PORTALS[portal]["minimum_delay"], float(delay))

    def _sleep_for_host(self, host: str, delay: float):
        with self._lock:
            wait = delay - (time.monotonic() - self._last_request.get(host, -math.inf))
        if wait > 0:
            time.sleep(wait)
        with self._lock:
            self._last_request[host] = time.monotonic()

    def _save(self, row, result):
        values = (str(row.get("listing_key") or ""), result["source_portal"], result.get("requested_url"),
                  result.get("final_url"), result["status"], result["checked_at"], result.get("http_status"),
                  result["detail"], int(result.get("identity_verified", False)), result.get("price_value"),
                  result.get("price_currency"), result.get("price_status", "PRICE_PENDING"),
                  json.dumps(result.get("photos", []), ensure_ascii=False))
        with self._connect() as db:
            db.execute("""INSERT INTO ad_verification
                (listing_key,source_portal,requested_url,final_url,status,checked_at,http_status,detail,
                 identity_verified,price_value,price_currency,price_status,photos_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(listing_key) DO UPDATE SET source_portal=excluded.source_portal,
                requested_url=excluded.requested_url,final_url=excluded.final_url,status=excluded.status,
                checked_at=excluded.checked_at,http_status=excluded.http_status,detail=excluded.detail,
                identity_verified=excluded.identity_verified,price_value=excluded.price_value,
                price_currency=excluded.price_currency,price_status=excluded.price_status,photos_json=excluded.photos_json""", values)
        return result

    def verify(self, row: dict, *, force: bool = False, include_page_html: bool = False,
               require_public_dns: bool = False, request_guard=None):
        key = str(row.get("listing_key") or "")
        url = str(row.get("canonical_url") or "")
        portal = _portal_for(row)
        if not key:
            return {"status": "PENDING", "detail": "MISSING_LISTING_KEY", "source_portal": portal}
        cached = self._cached(key)
        if not force and self._fresh(cached, url):
            return cached
        now = _utc_now().isoformat()
        base = {"source_portal": portal, "requested_url": url, "final_url": None,
                "status": "PENDING", "checked_at": now, "http_status": None,
                "detail": "NOT_CHECKED", "identity_verified": False,
                "price_value": None, "price_currency": None, "price_status": "PRICE_PENDING", "photos": []}
        if portal not in PORTALS or not url:
            base["detail"] = "NO_PUBLIC_SOURCE_URL"
            return self._save(row, base)
        if portal == "procasa" and "backoffice" in urlsplit(url).path.casefold():
            base["detail"] = "INTERNAL_SOURCE_URL_NOT_PUBLIC"
            return self._save(row, base)
        if not _safe_url(url, portal):
            base["detail"] = "UNSAFE_OR_UNSUPPORTED_SOURCE_URL"
            return self._save(row, base)
        ad_id = _stable_ad_id(url, portal)
        if not ad_id:
            base["detail"] = "NO_STABLE_LISTING_ID"
            return self._save(row, base)
        if request_guard:
            request_guard("policy")
        allowed, policy_detail, delay = self._policy_allows(url, portal)
        if not allowed:
            status = ("BLOCKED" if policy_detail.endswith("POLICY_BLOCKED") or policy_detail.endswith("DISALLOWED")
                      else "CONNECTION_ERROR" if policy_detail.endswith("POLICY_CONNECTION_ERROR")
                      else "PORTAL_ERROR" if policy_detail.endswith("POLICY_PORTAL_ERROR")
                      else "PENDING")
            base.update(status=status, detail=policy_detail)
            return self._save(row, base)
        host = urlsplit(url).hostname or ""
        if require_public_dns and not _public_dns_destination(host):
            base.update(status="BLOCKED", detail="NON_PUBLIC_DNS_DESTINATION")
            return self._save(row, base)
        self._sleep_for_host(host, delay)
        opener = build_opener(_PortalRedirectHandler(portal, require_public_dns=require_public_dns))
        if request_guard:
            request_guard("page")
        request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
        try:
            with opener.open(request, timeout=self.timeout) as response:
                code = int(response.status)
                final_url = response.geturl()
                raw = response.read(MAX_PAGE_BYTES + 1)
                if len(raw) > MAX_PAGE_BYTES:
                    raw = raw[:MAX_PAGE_BYTES]
                body = raw.decode(response.headers.get_content_charset() or "utf-8", "replace")
        except HTTPError as exc:
            code, final_url, body = exc.code, exc.geturl(), ""
            if code in {404, 410}:
                base.update(status="REMOVED", detail=f"HTTP_{code}", http_status=code, final_url=final_url)
            elif code in {401, 403, 429}:
                base.update(status="BLOCKED", detail=f"HTTP_{code}", http_status=code, final_url=final_url)
            elif code >= 500:
                base.update(status="PORTAL_ERROR", detail=f"HTTP_{code}", http_status=code, final_url=final_url)
            else:
                base.update(status="PENDING", detail=f"HTTP_{code}", http_status=code, final_url=final_url)
            return self._save(row, base)
        except Exception as exc:
            kind = "CONNECTION_ERROR"
            detail = "CONNECTION_TIMEOUT" if "timed out" in str(exc).casefold() else "CONNECTION_FAILED"
            if "redirect_outside_source_domain" in str(exc):
                kind, detail = "BLOCKED", "REDIRECT_OUTSIDE_SOURCE_DOMAIN"
            base.update(status=kind, detail=detail)
            return self._save(row, base)
        base.update(http_status=code, final_url=final_url)
        if code in {404, 410}:
            base.update(status="REMOVED", detail=f"HTTP_{code}")
            return self._save(row, base)
        if code in {401, 403, 429}:
            base.update(status="BLOCKED", detail=f"HTTP_{code}")
            return self._save(row, base)
        if code >= 500:
            page_text = fold(body[:80_000])
            if any(marker in page_text for marker in BLOCK_MARKERS):
                base.update(status="BLOCKED", detail="ANTI_BOT_CHALLENGE")
            else:
                base.update(status="PORTAL_ERROR", detail=f"HTTP_{code}")
            return self._save(row, base)
        if code < 200 or code >= 300:
            base.update(status="PENDING", detail=f"HTTP_{code}")
            return self._save(row, base)
        page = _PageData()
        try:
            page.feed(body)
            page.close()
        except Exception:
            base.update(status="PENDING", detail="HTML_PARSE_ERROR")
            return self._save(row, base)
        content = fold(" ".join(page.title_parts + page.text))
        if any(marker in content for marker in EXPIRED_MARKERS):
            base.update(status="EXPIRED", detail="EXPIRATION_MARKER")
            return self._save(row, base)
        if any(marker in content for marker in REMOVED_MARKERS):
            base.update(status="REMOVED", detail="REMOVAL_MARKER")
            return self._save(row, base)
        if any(marker in content[:100_000] for marker in BLOCK_MARKERS):
            base.update(status="BLOCKED", detail="ANTI_BOT_CHALLENGE")
            return self._save(row, base)
        requested_id = _stable_ad_id(url, portal)
        candidate_urls = [final_url, *page.canonical, *page.og_url]
        matched = [candidate for candidate in candidate_urls
                   if _safe_url(urljoin(final_url, candidate), portal)
                   and _stable_ad_id(urljoin(final_url, candidate), portal) == requested_id]
        if not matched:
            status = "LINK_MODIFIED" if final_url.rstrip("/") != url.rstrip("/") else "PENDING"
            base.update(status=status, detail="LISTING_ID_NOT_CONFIRMED", identity_verified=False)
            return self._save(row, base)
        preferred = next((u for u in page.canonical + page.og_url
                          if _stable_ad_id(urljoin(final_url, u), portal) == requested_id), final_url)
        verified_url = urljoin(final_url, preferred)
        price_value, price_currency = _price_observation(page)
        price_status = "PRICE_UNREADABLE"
        if price_value and price_currency not in {"CLP", "UF"}:
            price_status = "UNKNOWN_CURRENCY"
        elif price_value and price_value > 0:
            saved_value = row.get("price_uf") if price_currency == "UF" else row.get("price_clp")
            saved_currency = str(row.get("price_currency") or "").upper()
            price_status = "PRICE_MATCH" if saved_currency == price_currency and number(saved_value) and abs(float(saved_value) - price_value) / max(float(saved_value), price_value) <= .01 else "PRICE_CHANGED"
        image_urls = []
        for raw_image in page.images:
            image = urljoin(final_url, raw_image)
            parsed_image = urlsplit(image)
            if (parsed_image.scheme == "https" and parsed_image.hostname and not parsed_image.username
                    and not parsed_image.password and image not in image_urls):
                image_urls.append(image)
            if len(image_urls) == 6:
                break
        changed = final_url.rstrip("/") != url.rstrip("/") or verified_url.rstrip("/") != url.rstrip("/")
        base.update(status="LINK_MODIFIED" if changed else "CURRENT",
                    detail="LIVE_LISTING_ID_CONFIRMED", identity_verified=True,
                    final_url=verified_url, price_value=price_value, price_currency=price_currency,
                    price_status=price_status, photos=image_urls)
        saved = self._save(row, base)
        # Callers that prepare local media may need the validated response for
        # one in-memory parse. Raw HTML is deliberately never persisted.
        if include_page_html and base.get("identity_verified") is True:
            saved["page_html"] = body
        return saved

    def stats(self, rows: dict[str, dict]):
        counts = defaultdict(Counter)
        latest = {}
        with self._connect() as db:
            for raw in db.execute("SELECT listing_key,source_portal,status,checked_at,requested_url FROM ad_verification"):
                latest[raw[0]] = raw[1:]
        now = _utc_now()
        tracked = ("current", "link_modified", "removed", "expired", "blocked", "connection_error", "portal_error", "pending")
        for key, row in rows.items():
            portal = _portal_for(row)
            counts[portal]["catalog_total"] += 1
            record = latest.get(key)
            if record and record[3] == str(row.get("canonical_url") or ""):
                dt = _parse_datetime(record[2])
                ttl = STATUS_TTL.get(record[1], STATUS_TTL["PENDING"])
                if dt and now - dt <= ttl:
                    counts[portal][record[1].casefold()] += 1
                    continue
            counts[portal]["pending"] += 1
        return {portal: {**{state: stats.get(state, 0) for state in tracked},
                         "catalog_total": stats["catalog_total"],
                         "checked_total": sum(stats.get(state, 0) for state in tracked if state != "pending")}
                for portal, stats in sorted(counts.items())}

    def _refresh_candidates(self, rows: dict[str, dict], limit: int):
        portal_rows = defaultdict(list)
        cached_by_key = {}
        with self._connect() as db:
            for record in db.execute("SELECT listing_key,requested_url,status,checked_at FROM ad_verification"):
                cached_by_key[record[0]] = {"requested_url": record[1], "status": record[2], "checked_at": record[3]}
        for key, row in rows.items():
            cached = cached_by_key.get(key)
            url = str(row.get("canonical_url") or "")
            if self._fresh(cached, url):
                continue
            checked = cached.get("checked_at", "") if cached else ""
            portal_rows[_portal_for(row)].append((checked, row))
        for bucket in portal_rows.values():
            bucket.sort(key=lambda item: item[0] or "")
        portals = sorted(portal_rows)
        chosen = []
        while portals and len(chosen) < limit:
            remaining = []
            for portal in portals:
                bucket = portal_rows[portal]
                if bucket and len(chosen) < limit:
                    chosen.append(bucket.pop(0)[1])
                if bucket:
                    remaining.append(portal)
            portals = remaining
        return chosen

    def refresh_progressively(self, rows: dict[str, dict], limit: int = 50, progress=None):
        candidates = self._refresh_candidates(rows, max(1, min(int(limit), 200)))
        results = Counter()
        total = len(candidates)
        for index, row in enumerate(candidates, 1):
            result = self.verify(row)
            results[f"{result['source_portal']}:{result['status']}"] += 1
            if progress:
                progress(index, total, result)
        return {"checked": total, "outcomes": dict(results), "by_portal": self.stats(rows)}
