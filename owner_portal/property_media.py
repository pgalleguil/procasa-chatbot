"""Verified public property media for monthly owner portal snapshots.

Network access belongs to the trusted preparation process. Portal requests only
read the already verified metadata persisted in the monthly snapshot.
"""

from __future__ import annotations

from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.request import HTTPRedirectHandler
import re
from typing import Any, Mapping
from urllib.parse import urljoin, urlsplit


PUBLIC_PROPERTY_BASE = "https://www.procasa.cl"
_ALLOWED_IMAGE_HOSTS = {"demoazimg.prop360.cl", "img.prop360.cl", "www.procasa.cl", "procasa.cl"}
_GALLERY_MARKER = re.compile(
    r"(?:gallery|galeria|galerias|fotorama|swiper|carousel|property[-_ ]?(?:images|photos|fotos))",
    re.IGNORECASE,
)
_NON_LISTING_MARKER = re.compile(
    r"(?:related|recommended|recomendad|relacionad|similar|suggested|publicidad|advertisement|ads?)",
    re.IGNORECASE,
)
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
              "param", "source", "track", "wbr"}


class _ListingMetadata(HTMLParser):
    def __init__(self, property_code: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.property_code = str(property_code)
        self.canonical: list[str] = []
        self.open_graph_url: list[str] = []
        self.open_graph_images: list[str] = []
        self.image_sources: list[str] = []
        self.gallery_images: list[dict[str, Any]] = []
        self.body_text: list[str] = []
        self.json_ld: list[str] = []
        self._script_type = ""
        self._stack: list[dict[str, Any]] = []

    @staticmethod
    def _srcset(value: str) -> list[tuple[int, str]]:
        candidates = []
        for part in str(value or "").split(","):
            pieces = part.strip().split()
            if not pieces:
                continue
            descriptor = pieces[1] if len(pieces) > 1 else "1x"
            width = 1
            if descriptor.endswith("w") and descriptor[:-1].isdigit():
                width = int(descriptor[:-1])
            elif descriptor.endswith("x"):
                try:
                    width = int(float(descriptor[:-1]) * 1000)
                except ValueError:
                    width = 1
            candidates.append((width, pieces[0]))
        return candidates

    def _append_gallery_image(self, value: str, *, source: str, gallery_id: str) -> None:
        candidate = str(value or "").strip()
        if not candidate:
            return
        self.gallery_images.append({"url": candidate, "source_attribute": source,
                                    "gallery_id": gallery_id or f"procasa:{self.property_code}:gallery"})

    def _gallery_candidate(self, tag: str, values: dict[str, str], gallery_id: str,
                           anchor_href: str | None) -> None:
        if tag == "img":
            self.image_sources.extend(values[key] for key in ("src", "data-src", "data-original", "data-lazy-src")
                                      if values.get(key))
            # Prefer an enclosing full-size image link, then the largest responsive image,
            # then lazy-load and ordinary source attributes. Never use the filename alone
            # as proof of identity: this candidate is also scoped to a verified gallery.
            if anchor_href and _looks_like_image(anchor_href):
                self._append_gallery_image(anchor_href, source="gallery-anchor-href", gallery_id=gallery_id)
            elif not (anchor_href and _looks_like_image(anchor_href)):
                picture_options = []
                for frame in reversed(self._stack):
                    if frame["tag"] == "picture":
                        picture_options = frame.get("picture_options", [])
                        break
                srcset = values.get("data-srcset") or values.get("srcset") or ""
                options = picture_options + self._srcset(srcset)
                if options:
                    _width, selected = max(options, key=lambda item: item[0])
                    self._append_gallery_image(selected, source="picture-or-img-srcset", gallery_id=gallery_id)
                else:
                    for key in ("data-original", "data-lazy-src", "data-src", "src"):
                        if values.get(key):
                            self._append_gallery_image(values[key], source=f"img-{key}", gallery_id=gallery_id)
        elif tag == "source":
            srcset = values.get("data-srcset") or values.get("srcset") or ""
            options = self._srcset(srcset)
            if options:
                picture = next((frame for frame in reversed(self._stack) if frame["tag"] == "picture"), None)
                if picture is not None:
                    picture.setdefault("picture_options", []).extend(options)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.casefold()
        values = {key.casefold(): value or "" for key, value in attrs}
        if tag == "link" and "canonical" in values.get("rel", "").casefold().split():
            self.canonical.append(values.get("href", ""))
        if tag == "meta":
            key = (values.get("property") or values.get("name") or "").casefold()
            if key == "og:url":
                self.open_graph_url.append(values.get("content", ""))
            elif key == "og:image":
                self.open_graph_images.append(values.get("content", ""))
        if tag == "script" and values.get("type", "").casefold() == "application/ld+json":
            self._script_type = "application/ld+json"

        inherited_excluded = bool(self._stack and self._stack[-1].get("excluded"))
        inherited_gallery = bool(self._stack and self._stack[-1].get("gallery"))
        marker_text = " ".join((values.get("id", ""), values.get("class", ""),
                                values.get("data-testid", ""), values.get("data-gallery", "")))
        excluded = inherited_excluded or bool(_NON_LISTING_MARKER.search(marker_text))
        declared_code = next((values.get(key, "").strip() for key in
                              ("data-property-code", "data-codigo", "data-listing-id")
                              if values.get(key, "").strip()), "")
        if declared_code and self.property_code and declared_code != self.property_code:
            excluded = True
        gallery = not excluded and (inherited_gallery or bool(_GALLERY_MARKER.search(marker_text)))
        gallery_id = next((frame.get("gallery_id") for frame in reversed(self._stack)
                           if frame.get("gallery_id")), None)
        if gallery and not gallery_id:
            gallery_id = (values.get("id") or values.get("data-gallery") or values.get("class") or
                          f"procasa:{self.property_code}:gallery")[:120]
        anchor_href = next((frame.get("anchor_href") for frame in reversed(self._stack)
                            if frame.get("anchor_href")), None)
        if tag == "a" and values.get("href"):
            anchor_href = values["href"]
        if tag.casefold() == "img" and values.get("src"):
            self.image_sources.append(values["src"])
        if gallery and tag in {"img", "source"}:
            self._gallery_candidate(tag, values, gallery_id or "", anchor_href)

        if tag not in _VOID_TAGS:
            self._stack.append({"tag": tag, "gallery": gallery, "excluded": excluded,
                                "gallery_id": gallery_id if gallery else None,
                                "anchor_href": anchor_href,
                                "picture_options": [] if tag == "picture" else None})

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        before = len(self._stack)
        self.handle_starttag(tag, attrs)
        if len(self._stack) > before:
            self._stack.pop()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index]["tag"] == tag:
                del self._stack[index:]
                break
        if tag == "script" and self._script_type == "application/ld+json":
            self._script_type = ""

    def handle_data(self, data: str) -> None:
        if self._script_type == "application/ld+json":
            self.json_ld.append(data)
        else:
            self.body_text.append(data)

def _looks_like_image(value: str) -> bool:
    parsed = urlsplit(str(value or "").strip())
    path = parsed.path.casefold()
    return (any(path.endswith(suffix) for suffix in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"))
            or ((parsed.hostname or "").casefold() in {"demoazimg.prop360.cl", "img.prop360.cl"}
                and "/img/propiedades/" in path))


def _property_url_matches(url: str, property_code: str) -> bool:
    try:
        parsed = urlsplit(str(url or "").strip())
        port = parsed.port
    except ValueError:
        return False
    path = parsed.path.rstrip("/")
    return (
        parsed.scheme.casefold() == "https"
        and parsed.hostname is not None
        and parsed.hostname.casefold() in {"procasa.cl", "www.procasa.cl"}
        and port in (None, 443)
        and path == f"/{property_code}"
        and not parsed.username
        and not parsed.password
    )


def _valid_image_url(value: str) -> bool:
    try:
        parsed = urlsplit(str(value or "").strip())
        port = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or "").casefold()
    return (
        parsed.scheme.casefold() == "https"
        and host in _ALLOWED_IMAGE_HOSTS
        and port in (None, 443)
        and bool(parsed.path)
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
    )


def _structured_gallery_images(parser: _ListingMetadata, property_code: str) -> list[dict[str, Any]]:
    import json

    output: list[dict[str, Any]] = []

    def visit(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            page_url = value.get("url") or value.get("@id")
            exact_listing = isinstance(page_url, str) and _property_url_matches(page_url, property_code)
            if exact_listing:
                images = value.get("image") or value.get("images") or []
                for image in images if isinstance(images, list) else [images]:
                    candidate = image.get("url") or image.get("contentUrl") if isinstance(image, dict) else image
                    if isinstance(candidate, str):
                        output.append({"url": candidate, "source_attribute": "jsonld-image",
                                       "gallery_id": f"procasa:{property_code}:jsonld"})
            for key in ("@graph", "mainEntity", "mainEntityOfPage"):
                if key in value:
                    visit(value[key])

    for block in parser.json_ld:
        try:
            visit(json.loads(block))
        except (TypeError, ValueError):
            continue
    return output


def parse_public_property_page(html: str, *, property_code: Any) -> dict[str, Any]:
    """Extract primary photo only when canonical/OG identity matches the code."""
    code = str(property_code or "").strip()
    if not code or not isinstance(html, str) or not html.strip():
        return {"status": "MISSING", "property_code_match": False, "hero_image_url": None}
    parser = _ListingMetadata(code)
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return {"status": "ERROR", "property_code_match": False, "hero_image_url": None}

    page_urls = [item for item in parser.open_graph_url + parser.canonical if item]
    matching_urls = [item for item in page_urls if _property_url_matches(item, code)]
    if not matching_urls or any(not _property_url_matches(item, code) for item in page_urls):
        return {"status": "IDENTITY_MISMATCH", "property_code_match": False, "hero_image_url": None}
    page_url = f"{PUBLIC_PROPERTY_BASE}/{code}"
    primary = next((urljoin(page_url, item.strip()) for item in parser.open_graph_images
                    if _valid_image_url(urljoin(page_url, item.strip()))), None)
    candidates = ([{"url": primary, "source_attribute": "og:image",
                    "gallery_id": f"procasa:{code}:hero"}] if primary else [])
    candidates.extend(parser.gallery_images)
    candidates.extend(_structured_gallery_images(parser, code))
    gallery: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in candidates:
        image_url = urljoin(page_url, str(item.get("url") or "").strip())
        if not _valid_image_url(image_url) or image_url in seen:
            continue
        seen.add(image_url)
        gallery.append({**item, "url": image_url, "position": len(gallery),
                        "property_code": code, "property_identity": f"procasa:{code}",
                        "property_code_match": True})
    return {
        "status": "FOUND" if gallery else "IMAGE_MISSING",
        "property_code_match": True,
        "public_page_url": page_url,
        "hero_image_url": primary or (gallery[0]["url"] if gallery else None),
        "gallery_images": gallery,
        "gallery_extraction_state": "PARTIAL" if gallery else "EMPTY",
        "gallery_completeness": "UNKNOWN",
        "image_source": "PROCASA_PUBLIC_PROPERTY" if gallery else None,
    }


def fetch_verified_property_media(property_code: Any, *, timeout: float = 15.0) -> dict[str, Any]:
    """Fetch one exact PROCASA listing and validate its primary image response.

    Intended for monthly preparation only; never call from portal request code.
    """
    import urllib.error
    import urllib.request

    code = str(property_code or "").strip()
    if not code or not code.isdigit():
        return {"status": "INVALID_CODE", "property_code_match": False, "hero_image_url": None}
    page_url = f"{PUBLIC_PROPERTY_BASE}/{code}"
    request = urllib.request.Request(
        page_url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; PROCASA-OwnerPortal-Monthly/1.0)", "Accept": "text/html"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(response.status)
            final_url = response.geturl()
            page_html = response.read(3_000_000).decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"status": "PAGE_ERROR", "property_code_match": False, "hero_image_url": None,
                "error_type": type(exc).__name__}
    if status < 200 or status >= 300 or not _property_url_matches(final_url, code):
        return {"status": "PAGE_MISMATCH", "http_status": status, "property_code_match": False, "hero_image_url": None}
    result = parse_public_property_page(page_html, property_code=code)
    result["http_status"] = status
    if not result.get("property_code_match"):
        return result
    image_url = result.get("hero_image_url")
    if image_url:
        image_request = urllib.request.Request(image_url, headers={"User-Agent": "Mozilla/5.0 (compatible; PROCASA-OwnerPortal-Monthly/1.0)", "Range": "bytes=0-511"})
        try:
            with urllib.request.urlopen(image_request, timeout=timeout) as response:
                content_type = str(response.headers.get("Content-Type", "")).split(";", 1)[0].strip().casefold()
                image_bytes = response.read(512)
                result["image_http_status"] = int(response.status)
                result["image_render_pass"] = 200 <= int(response.status) < 300 and content_type.startswith("image/") and bool(image_bytes)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            result["image_render_pass"] = False
            result["image_error_type"] = type(exc).__name__
    if result.get("status") == "FOUND" and not result.get("image_render_pass"):
        result["status"] = "IMAGE_ERROR"
    if result.get("status") == "FOUND":
        result["verified_property_code"] = code
        result["verified_at"] = datetime.now(timezone.utc)
        result["public_page_active"] = True
    return result


class _TrustedImageRedirectHandler(HTTPRedirectHandler):
    """Redirects stay on the exact image-host allowlist and public IP space."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        from urllib.error import URLError
        from urllib.parse import urlsplit
        from chatbot.local_property_verifier import _public_dns_destination

        parsed = urlsplit(newurl)
        if not _valid_image_url(newurl):
            raise URLError("media_redirect_outside_allowlist")
        if not _public_dns_destination(parsed.hostname or ""):
            raise URLError("media_redirect_to_non_public_address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_verified_property_gallery_local(property_code: Any, *, verifier,
                                          max_images: int = 30,
                                          max_image_bytes: int = 10 * 1024 * 1024,
                                          max_batch_bytes: int = 250 * 1024 * 1024,
                                          max_requests: int = 250,
                                          retries: int = 2,
                                          request_guard=None,
                                          progress=None) -> dict[str, Any]:
    """Fetch a bounded gallery using the existing verifier's robots/rate policy.

    This is an explicit local-preparation operation. It does not run during
    search or the owner-portal flow. Image bytes are returned only in memory so
    the caller can hash/validate/analyze them; this helper writes no binaries.
    """
    import io
    import ipaddress
    import socket
    import time
    from chatbot.local_property_verifier import _public_dns_destination
    from urllib.error import HTTPError, URLError
    from urllib.parse import urlsplit
    from urllib.request import Request, build_opener

    code = str(property_code or "").strip()
    if not code.isdigit():
        return {"status": "INVALID_CODE", "property_code_match": False, "gallery_images": []}
    if (not 1 <= int(max_images) <= 30 or not 1 <= int(max_image_bytes) <= 10 * 1024 * 1024
            or not 1 <= int(max_batch_bytes) <= 250 * 1024 * 1024
            or not 1 <= int(max_requests) <= 250 or not 0 <= int(retries) <= 2):
        raise ValueError("media recovery limits may only be reduced from their safe defaults")

    page_url = f"{PUBLIC_PROPERTY_BASE}/{code}"
    request_count = 0

    def guard(kind):
        nonlocal request_count
        request_count += 1
        if request_count > max_requests:
            raise RuntimeError("REQUEST_BUDGET_REACHED")
        if request_guard:
            request_guard(kind)

    try:
        page = verifier.verify({"listing_key": f"procasa:{code}:MEDIA",
                                "source_type": "PROCASA", "source_portal": "procasa",
                                "canonical_url": page_url}, force=True,
                               include_page_html=True, require_public_dns=True,
                               request_guard=guard)
    except RuntimeError:
        return {"status": "PENDING", "detail": "REQUEST_BUDGET_REACHED",
                "property_code_match": False, "public_page_url": page_url,
                "gallery_images": [], "gallery_completeness": "UNKNOWN",
                "requests_used": request_count}
    page_state = page.get("status")
    if page_state not in {"CURRENT", "LINK_MODIFIED"} or page.get("identity_verified") is not True:
        return {"status": page_state or "PENDING", "detail": page.get("detail"),
                "http_status": page.get("http_status"), "property_code_match": False,
                "public_page_url": page_url, "gallery_images": [], "gallery_completeness": "UNKNOWN",
                "blocked": page_state == "BLOCKED"}
    html = page.pop("page_html", None)
    parsed = parse_public_property_page(html or "", property_code=code)
    if parsed.get("property_code_match") is not True:
        return {"status": "IDENTITY_MISMATCH", "property_code_match": False,
                "public_page_url": page_url, "gallery_images": [], "gallery_completeness": "UNKNOWN"}
    candidates = parsed.get("gallery_images") or []
    output = []
    byte_total = 0
    downloaded_count = 0
    blocked_hosts: set[str] = set()
    delay_by_host: dict[str, float] = {}
    for item in candidates:
        candidate = dict(item)
        url = str(candidate.get("url") or "")
        parsed_url = urlsplit(url)
        host = parsed_url.hostname or ""
        candidate.update({"source": "PROCASA_PUBLIC_PROPERTY", "http_status": None,
                          "validation_status": "FETCH_PENDING", "image_sha256": None,
                          "mime_type": None, "width": None, "height": None,
                          "size_bytes": None})
        if (candidate.get("property_identity") != f"procasa:{code}"
                or candidate.get("property_code_match") is not True or not _valid_image_url(url)):
            candidate["validation_status"] = "INVALID"
            output.append(candidate)
            continue
        if downloaded_count >= max_images:
            output.append(candidate)
            continue
        if request_count >= max_requests or byte_total >= max_batch_bytes:
            output.append(candidate)
            continue
        if host in blocked_hosts:
            candidate["validation_status"] = "BLOCKED"
            output.append(candidate)
            continue
        try:
            guard("image_policy")
        except RuntimeError:
            candidate["policy_detail"] = "REQUEST_BUDGET_REACHED"
            output.append(candidate)
            break
        allowed, policy_detail, delay = verifier._policy_allows(url, "procasa_images")
        if not allowed:
            candidate.update(validation_status="BLOCKED" if "BLOCKED" in policy_detail or "DISALLOWED" in policy_detail
                             else "FETCH_PENDING", policy_detail=policy_detail)
            blocked_hosts.add(host)
            output.append(candidate)
            continue
        delay_by_host[host] = max(float(delay), 2.0)
        try:
            addresses = {ipaddress.ip_address(value[4][0]) for value in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
        except (OSError, ValueError):
            addresses = set()
        if not addresses or not all(address.is_global for address in addresses):
            candidate.update(validation_status="BLOCKED", policy_detail="NON_PUBLIC_DNS_DESTINATION")
            blocked_hosts.add(host)
            output.append(candidate)
            continue
        succeeded = False
        for attempt in range(retries + 1):
            try:
                guard("image_fetch")
            except RuntimeError:
                candidate["policy_detail"] = "REQUEST_BUDGET_REACHED"
                break
            verifier._sleep_for_host(host, delay_by_host[host])
            try:
                request = Request(url, headers={"User-Agent": "PROCASA-LocalMediaIndexer/1.0 (local, read-only)",
                                                "Accept": "image/jpeg,image/png,image/webp,image/gif"})
                with build_opener(_TrustedImageRedirectHandler()).open(request, timeout=verifier.timeout) as response:
                    status = int(response.status)
                    final_url = response.geturl()
                    content_type = str(response.headers.get("Content-Type", "")).split(";", 1)[0].casefold()
                    payload = response.read(max_image_bytes + 1)
                candidate.update(http_status=status, final_url=final_url)
                final_host = urlsplit(final_url).hostname or ""
                if not _valid_image_url(final_url) or not _public_dns_destination(final_host):
                    candidate.update(validation_status="BLOCKED", policy_detail="UNTRUSTED_FINAL_IMAGE_DESTINATION")
                    blocked_hosts.add(host)
                    output.append(candidate)
                    break
                if status in {401, 403, 429}:
                    candidate["validation_status"] = "BLOCKED"
                    blocked_hosts.add(host)
                    break
                if status < 200 or status >= 300 or len(payload) > max_image_bytes:
                    candidate["validation_status"] = "ERROR"
                    break
                if not content_type.startswith("image/"):
                    candidate.update(validation_status="INVALID", policy_detail="CONTENT_TYPE_NOT_IMAGE")
                    break
                try:
                    from PIL import Image
                    with Image.open(io.BytesIO(payload)) as image:
                        image.verify()
                        width, height, image_format = image.size[0], image.size[1], image.format
                    if width < 1 or height < 1 or width * height > 100_000_000:
                        raise ValueError("invalid_dimensions")
                except Exception:
                    candidate.update(validation_status="INVALID", policy_detail="CORRUPT_OR_UNSUPPORTED_IMAGE")
                    break
                supported = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}
                if supported.get(str(image_format or "").upper()) != content_type:
                    candidate.update(validation_status="INVALID", policy_detail="MIME_CONTENT_MISMATCH")
                    break
                if byte_total + len(payload) > max_batch_bytes:
                    candidate["policy_detail"] = "BATCH_BYTE_BUDGET_REACHED"
                    break
                byte_total += len(payload)
                candidate.update(validation_status="CONTENT_VALIDATED", image_sha256=__import__("hashlib").sha256(payload).hexdigest(),
                                 mime_type=content_type, width=width, height=height,
                                 size_bytes=len(payload), image_bytes=payload)
                downloaded_count += 1
                succeeded = True
                break
            except HTTPError as exc:
                candidate.update(http_status=int(exc.code), validation_status=("BLOCKED" if exc.code in {401, 403, 429} else "ERROR"))
                if exc.code in {401, 403, 429}:
                    blocked_hosts.add(host)
                    break
            except (URLError, TimeoutError, OSError) as exc:
                detail = str(getattr(exc, "reason", exc)).casefold()
                candidate.update(validation_status=("BLOCKED" if "redirect" in detail or "non_public" in detail else "ERROR"),
                                 policy_detail=type(exc).__name__)
                if candidate["validation_status"] == "BLOCKED":
                    blocked_hosts.add(host)
                    break
                if attempt < retries:
                    time.sleep(min(2 ** attempt, 4))
            if progress:
                progress(len(output) + 1, len(candidates), candidate["validation_status"])
        if not succeeded and candidate["validation_status"] == "FETCH_PENDING" and request_count >= max_requests:
            candidate["policy_detail"] = "REQUEST_BUDGET_REACHED"
        output.append(candidate)
    public_view = {key: value for key, value in parsed.items() if key != "gallery_images"}
    return {**public_view, "status": "PARTIAL" if output else "EMPTY",
            "page_status": page_state, "http_status": page.get("http_status"),
            "final_url": page.get("final_url"), "property_code_match": True,
            "gallery_images": output, "gallery_reference_count": len(candidates),
            "gallery_completeness": "UNKNOWN", "requests_used": request_count,
            "downloaded_images": downloaded_count,
            "downloaded_bytes": byte_total,
            "page_sha256": __import__("hashlib").sha256((html or "").encode("utf-8")).hexdigest()}


def verified_media_for_property(
    property_code: Any,
    *,
    monthly: Mapping[str, Any] | None = None,
    row: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return existing verified same-property media metadata, without network."""
    code = str(property_code or "").strip()
    candidates: list[Mapping[str, Any]] = []
    if isinstance(monthly, Mapping):
        candidates.extend([
            monthly.get("property_media") if isinstance(monthly.get("property_media"), Mapping) else {},
            ((monthly.get("property") or {}).get("property_media"))
            if isinstance(monthly.get("property"), Mapping) and isinstance(monthly.get("property", {}).get("property_media"), Mapping) else {},
        ])
    if isinstance(row, Mapping):
        snapshot = row.get("campaign_snapshot") if isinstance(row.get("campaign_snapshot"), Mapping) else {}
        candidates.extend([
            snapshot.get("property_media") if isinstance(snapshot.get("property_media"), Mapping) else {},
            row.get("property_media") if isinstance(row.get("property_media"), Mapping) else {},
        ])
    for item in candidates:
        page_ok = _property_url_matches(str(item.get("public_page_url") or ""), code)
        if (str(item.get("verified_property_code") or "").strip() == code
                and item.get("image_source") in {"PROCASA_PUBLIC_PROPERTY", "EXISTING_PROPERTY_DATA", "HISTORICAL_PROPERTY_IMAGE"}
                and page_ok
                and _valid_image_url(str(item.get("hero_image_url") or ""))):
            return dict(item)
    return None


def verified_historical_media(email_html: str | None, property_code: Any) -> dict[str, Any] | None:
    """Accept a historical email image only when its asset filename binds to code."""
    import re
    from urllib.parse import unquote

    code = str(property_code or "").strip()
    if not code or not isinstance(email_html, str) or not email_html.strip():
        return None
    parser = _ListingMetadata()
    try:
        parser.feed(email_html)
        parser.close()
    except Exception:
        return None
    for value in parser.image_sources:
        if not _valid_image_url(value):
            continue
        filename = unquote(urlsplit(value).path.rsplit("/", 1)[-1])
        if re.match(rf"^{re.escape(code)}(?:[_-]|\.)", filename, re.IGNORECASE):
            return {
                "public_page_url": f"{PUBLIC_PROPERTY_BASE}/{code}",
                "hero_image_url": value,
                "image_source": "HISTORICAL_PROPERTY_IMAGE",
                "verified_property_code": code,
            }
    return None


def verified_media_from_property_record(record: Mapping[str, Any] | None, property_code: Any) -> dict[str, Any] | None:
    """Extract an image only from a property record whose own code matches."""
    code = str(property_code or "").strip()
    if not isinstance(record, Mapping) or not code:
        return None
    record_code = str(record.get("codigo") or record.get("property_code") or record.get("listing_id") or "").strip()
    if record_code != code:
        return None
    candidates: list[Any] = []
    for key in ("main_image_url", "image_url", "photo_url", "foto_principal", "imagen_principal"):
        if record.get(key):
            candidates.append(record[key])
    for key in ("image_urls", "images", "photos", "fotos", "imagenes"):
        value = record.get(key)
        if isinstance(value, (list, tuple)):
            candidates.extend(value)
        elif value:
            candidates.append(value)
    for value in candidates:
        if isinstance(value, Mapping):
            value = value.get("url") or value.get("src") or value.get("image_url")
        if isinstance(value, str) and _valid_image_url(value):
            return {
                "public_page_url": f"{PUBLIC_PROPERTY_BASE}/{code}",
                "hero_image_url": value,
                "image_source": "EXISTING_PROPERTY_DATA",
                "verified_property_code": code,
            }
    return None
