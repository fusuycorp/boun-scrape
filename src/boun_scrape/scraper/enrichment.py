"""Async enrichment workflows for course descriptions, syllabus PDFs, and university catalogs."""

import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import re
import socket
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.errors import DependencyError, PdfReadError

from boun_scrape.domain.models import CatalogDescription, Course, CourseSyllabus
from boun_scrape.scraper.client import (
    BounError,
    BounScraperClient,
    RecaptchaBlockedError,
    SessionExpiredError,
)
from boun_scrape.scraper.parser import (
    normalize_course_code,
    normalize_desc_url,
    parse_catalog_descriptions,
    parse_catalog_index,
    parse_course_description_page,
)

logger = logging.getLogger(__name__)

CATALOG_BASE_URL = "https://bogazici.edu.tr"
CATALOG_INDEX_SOURCES: tuple[tuple[str, str], ...] = (
    ("en", "https://bogazici.edu.tr/en/pages/undergraduate-catalogue/213"),
    ("tr", "https://bogazici.edu.tr/tr/pages/lisans-programlari/301"),
    ("en", "https://bogazici.edu.tr/en/pages/graduate-catalogue/215"),
    ("tr", "https://bogazici.edu.tr/tr/pages/lisansustu-programlari/302"),
)

MAX_SYLLABUS_BYTES = 15 * 1024 * 1024  # 15 MiB ceiling for downloaded syllabus files
MAX_EXTERNAL_REDIRECTS = 5
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "metadata.google.internal"})
_REGISTRATION_HOSTS = frozenset({"registration.bogazici.edu.tr", "registration.boun.edu.tr"})


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Reject non-global IPs (CGNAT 100.64/10, loopback, RFC1918, link-local, reserved)."""
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None and _is_disallowed_ip(mapped):
        return True
    return (
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


async def _resolve_and_validate_ips(hostname: str, port: int) -> list[str]:
    """Resolve DNS for hostname, reject any disallowed IP, and return unique validated IPs."""
    loop = asyncio.get_running_loop()
    try:
        addr_info = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Failed DNS resolution for '{hostname}': {exc}") from exc

    if not addr_info:
        raise ValueError(f"No DNS records found for '{hostname}'")

    validated_ips: list[str] = []
    seen: set[str] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in addr_info:
        ip_obj = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        if _is_disallowed_ip(ip_obj):
            raise ValueError(f"Blocked DNS resolution to disallowed IP '{ip_obj}' for '{hostname}'")
        canonical_ip = str(ip_obj)
        if canonical_ip not in seen:
            seen.add(canonical_ip)
            validated_ips.append(canonical_ip)
    return validated_ips


async def _verify_resolved_ips(hostname: str, port: int) -> None:
    """Resolve DNS for hostname and reject any private/reserved target IPs."""
    await _resolve_and_validate_ips(hostname, port)


async def resolve_and_validate_url(url: str, *, resolve_dns: bool = True) -> tuple[str, list[str]]:
    """Validate an external URL against SSRF and return (url, validated_ips)."""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: '{parsed.scheme}'")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("Missing hostname in external URL")
    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith((".local", ".internal", ".localhost")):
        raise ValueError(f"Blocked internal/local hostname: '{hostname}'")

    try:
        ip_literal = ipaddress.ip_address(hostname)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if _is_disallowed_ip(ip_literal):
            raise ValueError(f"Blocked disallowed IP address: '{hostname}'")
        return url, [str(ip_literal)]

    if resolve_dns:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        ips = await _resolve_and_validate_ips(hostname, port)
        return url, ips
    return url, []


async def validate_external_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate an external syllabus/catalog URL against SSRF and unsafe schemes."""
    validated_url, _ = await resolve_and_validate_url(url, resolve_dns=resolve_dns)
    return validated_url


def _build_pinned_target(
    url: str, pinned_ip: str | None
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Rewrite URL host to pinned_ip with Host header and HTTPS SNI hostname extension."""
    if pinned_ip is None:
        return url, {}, {}
    parsed = urllib.parse.urlparse(url)
    host_literal = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = f"{host_literal}:{parsed.port}" if parsed.port else host_literal
    pinned_url = urllib.parse.urlunparse(parsed._replace(netloc=pinned_netloc))
    raw_netloc = parsed.netloc.rsplit("@", 1)[-1]
    headers = {"Host": raw_netloc} if raw_netloc else {}
    extensions: dict[str, Any] = {}
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if parsed.scheme.lower() == "https" and hostname:
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            extensions["sni_hostname"] = hostname
    return pinned_url, headers, extensions


async def _gather_tasks_with_cleanup(coros: list[Any]) -> list[Any]:
    """Run coroutines via tasks and cancel unfinished siblings if any raises."""
    if not coros:
        return []
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _resolve_url(base_url: str, raw_url: str) -> str:
    """Resolve relative URLs against base_url while preserving absolute URLs."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    return urllib.parse.urljoin(base_url.rstrip("/") + "/", cleaned)


def _normalize_text(raw_text: str) -> str:
    """Normalize extracted text lines cleanly for search indexing and storage."""
    cleaned = (raw_text or "").replace("\x00", "")
    lines = [" ".join(line.split()) for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _extract_docx_text(raw_bytes: bytes, url: str = "") -> str:
    """Extract plain text paragraphs from an OOXML .docx ZIP archive safely."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        paragraphs: list[str] = []
        for para in root.iter():
            if para.tag.endswith("}p") or para.tag == "p":
                runs = [
                    elem.text
                    for elem in para.iter()
                    if (elem.tag.endswith("}t") or elem.tag == "t") and elem.text
                ]
                if runs:
                    paragraphs.append("".join(runs))
        return _normalize_text("\n".join(paragraphs))
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, OSError) as exc:
        logger.warning("Failed to extract text from DOCX %s: %s", url or "<bytes>", exc)
        return ""


def _decode_html_bytes(raw_bytes: bytes) -> str:
    """Decode HTML bytes trying UTF-8 first, falling back to Turkish windows-1254 before replacement."""
    for encoding in ("utf-8", "windows-1254"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _extract_pdf_text(raw_bytes: bytes, url: str = "") -> str:
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
        pages_text = [(page.extract_text() or "") for page in reader.pages]
        return _normalize_text("\n".join(pages_text))
    except (PdfReadError, DependencyError, ValueError, TypeError, OSError, KeyError) as exc:
        logger.warning("Failed to extract text from PDF %s: %s", url or "<bytes>", exc)
        return ""
    except Exception as exc:
        logger.warning("Unexpected error extracting text from PDF %s: %s", url or "<bytes>", exc)
        return ""


def extract_text_from_bytes(
    raw_bytes: bytes, content_type: str = "", url: str = ""
) -> str:
    """Extract searchable plain text from PDF, DOCX, HTML, or plain-text payloads."""
    if not raw_bytes:
        return ""

    ctype = (content_type or "").lower()
    url_lower = (url or "").lower()

    if "pdf" in ctype or url_lower.endswith(".pdf") or raw_bytes[:5] == b"%PDF-":
        return _extract_pdf_text(raw_bytes, url)

    if (
        url_lower.endswith(".docx")
        or "wordprocessingml" in ctype
        or raw_bytes[:4] == b"PK\x03\x04"
    ):
        return _extract_docx_text(raw_bytes, url)

    if raw_bytes[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" or "msword" in ctype:
        return ""

    if "html" in ctype or url_lower.endswith((".htm", ".html", ".asp", ".aspx")):
        try:
            decoded = _decode_html_bytes(raw_bytes)
            soup = BeautifulSoup(decoded, "html.parser")
            for tag in soup(["script", "style"]):
                tag.decompose()
            return _normalize_text(soup.get_text("\n"))
        except (ValueError, TypeError) as exc:
            logger.warning("Failed to extract text from HTML %s: %s", url or "<bytes>", exc)
            return ""

    if ctype.startswith("text/") or ctype in ("application/json", "application/xml", "text/xml"):
        return _normalize_text(_decode_html_bytes(raw_bytes))

    return ""


def _compute_catalog_hash(en_text: str, tr_text: str) -> str:
    """Compute deterministic SHA-256 hash over merged EN/TR catalog descriptions."""
    payload = json.dumps(
        {"en": en_text or "", "tr": tr_text or ""},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _fetch_desc_pages(
    client: BounScraperClient,
    unique_desc_urls: list[str],
    sem: asyncio.Semaphore,
) -> tuple[dict[str, tuple[str, str]], set[str]]:
    """Fetch intermediate coursedescription.asp pages concurrently."""
    desc_results: dict[str, tuple[str, str]] = {}
    failed_desc_urls: set[str] = set()

    async def _fetch_one(abs_desc_url: str) -> None:
        fetch_url = normalize_desc_url(abs_desc_url)
        async with sem:
            try:
                resp = await client.get(fetch_url)
                desc_link, syl_link = parse_course_description_page(resp.text)
                if syl_link:
                    syl_link = urllib.parse.urljoin(fetch_url, syl_link.strip())
                desc_results[abs_desc_url] = (desc_link, syl_link)
                if fetch_url != abs_desc_url:
                    desc_results[fetch_url] = (desc_link, syl_link)
            except (asyncio.CancelledError, RecaptchaBlockedError, SessionExpiredError):
                raise
            except (httpx.HTTPError, BounError) as exc:
                logger.warning("Failed fetching desc page %s: %s", fetch_url, exc)
                failed_desc_urls.add(abs_desc_url)
                if fetch_url != abs_desc_url:
                    failed_desc_urls.add(fetch_url)

    await _gather_tasks_with_cleanup([_fetch_one(u) for u in unique_desc_urls])
    return desc_results, failed_desc_urls


def _apply_desc_links_to_courses(
    client_base_url: str,
    courses: list[Course],
    desc_results: dict[str, tuple[str, str]],
    failed_desc_urls: set[str],
    prev_by_key: dict[tuple[str, str, str], Course],
) -> list[str]:
    """Attach resolved desc/syllabus links onto courses and collect unique syllabus URLs."""
    unique_syllabus_urls: list[str] = []
    seen_syl: set[str] = set()
    for course in courses:
        if not course.desc_url:
            continue
        abs_desc = normalize_desc_url(_resolve_url(client_base_url, normalize_desc_url(course.desc_url)))
        course.desc_url = abs_desc
        if abs_desc in failed_desc_urls:
            prev = prev_by_key.get((course.department, course.course_code, course.section))
            if prev is not None:
                course.description_link_url = prev.description_link_url
                course.syllabus_url = prev.syllabus_url
                course.syllabus_hash = prev.syllabus_hash
            continue

        desc_link, syl_link = desc_results.get(abs_desc, ("", ""))
        course.description_link_url = desc_link
        course.syllabus_url = syl_link
        if syl_link and syl_link not in seen_syl:
            seen_syl.add(syl_link)
            unique_syllabus_urls.append(syl_link)
    return unique_syllabus_urls


async def _read_capped_stream_body(resp: httpx.Response, current_url: str, max_bytes: int) -> bytes:
    """Stream an HTTP response body while enforcing max_bytes."""
    content_len = resp.headers.get("content-length")
    if content_len and content_len.isdigit() and int(content_len) > max_bytes:
        raise ValueError(
            f"Syllabus exceeds max size ({content_len} > {max_bytes} bytes): {current_url}"
        )
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(
                f"Syllabus stream exceeded max size ({max_bytes} bytes): {current_url}"
            )
    return bytes(buf)


async def _execute_pinned_stream_hop(
    ext_client: httpx.AsyncClient,
    current_url: str,
    pinned_ips: list[str],
    base_headers: dict[str, str],
    *,
    resolve_dns: bool,
    max_bytes: int,
) -> tuple[str, int, bytes | str, httpx.Headers]:
    """Execute one GET stream hop pinned to validated IPs with ConnectError fallback."""
    targets: list[str | None] = list(pinned_ips) if (resolve_dns and pinned_ips) else [None]
    for idx, pinned_ip in enumerate(targets):
        target_url, pin_headers, extensions = _build_pinned_target(current_url, pinned_ip)
        req_headers = {**base_headers, **pin_headers}
        stream_kwargs: dict[str, Any] = {
            "headers": req_headers or None,
            "follow_redirects": False,
        }
        if extensions:
            stream_kwargs["extensions"] = extensions
        try:
            async with ext_client.stream("GET", target_url, **stream_kwargs) as resp:
                if resp.status_code in _REDIRECT_STATUS_CODES:
                    location = resp.headers.get("location")
                    if not location:
                        raise httpx.HTTPStatusError(
                            f"HTTP {resp.status_code} missing Location",
                            request=resp.request,
                            response=resp,
                        )
                    return "redirect", resp.status_code, location.strip(), resp.headers
                if resp.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}", request=resp.request, response=resp
                    )
                if resp.status_code == 304:
                    return "done", 304, b"", resp.headers
                body = await _read_capped_stream_body(resp, current_url, max_bytes)
                return "done", resp.status_code, body, resp.headers
        except httpx.ConnectError:
            if idx + 1 < len(targets):
                continue
            raise
    raise ValueError(f"No target IP available for {current_url}")


async def _stream_capped_external_response(
    ext_client: httpx.AsyncClient,
    syl_url: str,
    cond_headers: dict[str, str],
    *,
    resolve_dns: bool,
    max_bytes: int = MAX_SYLLABUS_BYTES,
) -> tuple[int, bytes, httpx.Headers]:
    """Fetch an external syllabus with manual SSRF redirect checks, IP pinning, and bounded RAM."""
    current_url, pinned_ips = await resolve_and_validate_url(syl_url, resolve_dns=resolve_dns)
    initial_origin = urllib.parse.urlparse(current_url).netloc.lower()

    for _hop in range(MAX_EXTERNAL_REDIRECTS + 1):
        base_headers = (
            dict(cond_headers)
            if urllib.parse.urlparse(current_url).netloc.lower() == initial_origin
            else {}
        )
        outcome, status_code, payload, resp_headers = await _execute_pinned_stream_hop(
            ext_client,
            current_url,
            pinned_ips,
            base_headers,
            resolve_dns=resolve_dns,
            max_bytes=max_bytes,
        )
        if outcome == "redirect":
            next_url = urllib.parse.urljoin(current_url, str(payload))
            current_url, pinned_ips = await resolve_and_validate_url(
                next_url, resolve_dns=resolve_dns
            )
            continue
        return status_code, bytes(payload), resp_headers

    raise ValueError(f"Exceeded max redirects ({MAX_EXTERNAL_REDIRECTS}) for {syl_url}")


def _build_conditional_headers(cached: CourseSyllabus | None) -> dict[str, str]:
    """Build ETag / Last-Modified request headers for conditional fetches."""
    if cached is None:
        return {}
    headers: dict[str, str] = {}
    if cached.etag:
        headers["If-None-Match"] = cached.etag
    if cached.last_modified:
        headers["If-Modified-Since"] = cached.last_modified
    return headers


def _is_registration_host(syl_url: str, reg_host: str) -> bool:
    """Return True strictly for the configured or canonical registration portal host."""
    parsed = urllib.parse.urlparse(syl_url)
    host = (parsed.hostname or "").lower()
    reg_hostname = reg_host.split(":", 1)[0].lower()
    return not host or host == reg_hostname or host in _REGISTRATION_HOSTS


async def _fetch_single_syllabus_payload(
    *,
    client: BounScraperClient,
    ext_client: httpx.AsyncClient,
    syl_url: str,
    cached: CourseSyllabus | None,
    reg_host: str,
    resolve_dns: bool,
    max_bytes: int,
    now_iso: str,
) -> tuple[CourseSyllabus | None, bool]:
    """Fetch one syllabus and return (CourseSyllabus, is_dirty_for_db_write)."""
    cond_headers = _build_conditional_headers(cached)
    if _is_registration_host(syl_url, reg_host):
        resp = await client.get(syl_url, headers=cond_headers or None)
        status_code, raw_bytes, headers = resp.status_code, resp.content, resp.headers
        if len(raw_bytes) > max_bytes:
            raise ValueError(f"Syllabus exceeds max size ({len(raw_bytes)} > {max_bytes} bytes): {syl_url}")
    else:
        status_code, raw_bytes, headers = await _stream_capped_external_response(
            ext_client, syl_url, cond_headers, resolve_dns=resolve_dns, max_bytes=max_bytes
        )

    if status_code == 304 and cached is not None:
        return cached, False

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    ctype = (headers.get("content-type") or "").split(";", 1)[0].strip().lower() or "application/octet-stream"
    etag = (headers.get("etag") or "").strip()
    last_mod = (headers.get("last-modified") or "").strip()

    if cached is not None and cached.sha256 == sha256:
        unchanged_meta = (
            cached.etag == etag
            and cached.last_modified == last_mod
            and cached.content_type == ctype
        )
        if unchanged_meta:
            return cached, False
        extracted = cached.extracted_text
    else:
        extracted = await asyncio.to_thread(extract_text_from_bytes, raw_bytes, ctype, syl_url)

    syllabus = CourseSyllabus(
        syllabus_url=syl_url,
        content_type=ctype,
        byte_size=len(raw_bytes),
        sha256=sha256,
        etag=etag,
        last_modified=last_mod,
        raw_content=raw_bytes,
        extracted_text=extracted,
        fetched_at=now_iso,
    )
    return syllabus, True


async def _fetch_syllabus_batch(
    *,
    client: BounScraperClient,
    ext_client: httpx.AsyncClient,
    unique_syllabus_urls: list[str],
    existing_syllabi: dict[str, CourseSyllabus],
    sem: asyncio.Semaphore,
    resolve_dns: bool,
    max_syllabus_bytes: int,
    verified_urls_out: list[str] | None = None,
) -> tuple[dict[str, CourseSyllabus], set[str], set[str]]:
    """Fetch all unique syllabus URLs concurrently while honoring failure isolation."""
    fetched_syllabi: dict[str, CourseSyllabus] = {}
    dirty_urls: set[str] = set()
    failed_syl_urls: set[str] = set()
    reg_host = urllib.parse.urlparse(client.base_url).netloc.lower()
    now_iso = datetime.now(UTC).isoformat()

    async def _fetch_one(syl_url: str) -> None:
        async with sem:
            try:
                syl, is_dirty = await _fetch_single_syllabus_payload(
                    client=client,
                    ext_client=ext_client,
                    syl_url=syl_url,
                    cached=existing_syllabi.get(syl_url),
                    reg_host=reg_host,
                    resolve_dns=resolve_dns,
                    max_bytes=max_syllabus_bytes,
                    now_iso=now_iso,
                )
                if syl is not None:
                    fetched_syllabi[syl_url] = syl
                    if is_dirty:
                        dirty_urls.add(syl_url)
            except (asyncio.CancelledError, RecaptchaBlockedError, SessionExpiredError):
                raise
            except (httpx.HTTPError, BounError, ValueError) as exc:
                logger.warning("Failed fetching syllabus %s: %s", syl_url, exc)
                failed_syl_urls.add(syl_url)
            except Exception as exc:
                logger.warning("Unexpected error fetching syllabus %s: %s", syl_url, exc)
                failed_syl_urls.add(syl_url)

    await _gather_tasks_with_cleanup([_fetch_one(u) for u in unique_syllabus_urls])
    if verified_urls_out is not None:
        verified_urls_out.extend(
            u for u in fetched_syllabi if u not in dirty_urls and u not in failed_syl_urls
        )
    return fetched_syllabi, dirty_urls, failed_syl_urls


def _reconcile_course_syllabi(
    courses: list[Course],
    fetched_syllabi: dict[str, CourseSyllabus],
    dirty_urls: set[str],
    failed_syl_urls: set[str],
    prev_by_key: dict[tuple[str, str, str], Course],
    existing_syllabi: dict[str, CourseSyllabus],
) -> list[CourseSyllabus]:
    """Attach syllabus SHA-256 hashes to courses and collect newly updated syllabus records."""
    updated_syllabi: list[CourseSyllabus] = []
    seen_saved: set[str] = set()
    for course in courses:
        syl_url = course.syllabus_url
        if not syl_url:
            continue
        if syl_url in failed_syl_urls:
            prev = prev_by_key.get((course.department, course.course_code, course.section))
            if prev is not None and prev.syllabus_url == syl_url:
                course.syllabus_hash = prev.syllabus_hash
            elif syl_url in existing_syllabi:
                course.syllabus_hash = existing_syllabi[syl_url].sha256
            continue

        syl_obj = fetched_syllabi.get(syl_url)
        if syl_obj is not None:
            course.syllabus_hash = syl_obj.sha256
            if syl_url in dirty_urls and syl_url not in seen_saved:
                seen_saved.add(syl_url)
                updated_syllabi.append(syl_obj)
    return updated_syllabi


def _is_iso_fresh(iso_ts: str | None, max_age_hours: int) -> bool:
    """Return True when an ISO/SQLite UTC timestamp is newer than max_age_hours."""
    if not iso_ts or max_age_hours <= 0:
        return False
    raw = iso_ts.strip().replace(" ", "T")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (datetime.now(UTC) - dt) < timedelta(hours=max_age_hours)


def _partition_fresh_desc_courses(
    client_base_url: str,
    courses: list[Course],
    prev_by_key: dict[tuple[str, str, str], Course],
    cached_syllabi: dict[str, CourseSyllabus],
    desc_refresh_hours: int,
) -> tuple[list[str], set[tuple[str, str, str]]]:
    """Carry forward fresh unchanged desc/syllabus links and return desc URLs still needing fetch."""
    fresh_keys: set[tuple[str, str, str]] = set()
    urls_to_fetch: list[str] = []
    seen_urls: set[str] = set()

    for course in courses:
        if not course.desc_url:
            continue
        abs_desc = normalize_desc_url(_resolve_url(client_base_url, normalize_desc_url(course.desc_url)))
        key = (course.department, course.course_code, course.section)
        prev = prev_by_key.get(key)
        prev_syl = cached_syllabi.get(prev.syllabus_url) if (prev and prev.syllabus_url) else None
        if (
            desc_refresh_hours > 0
            and prev is not None
            and prev.desc_url == abs_desc
            and prev_syl is not None
            and _is_iso_fresh(prev_syl.fetched_at, desc_refresh_hours)
        ):
            course.desc_url = abs_desc
            course.description_link_url = prev.description_link_url
            course.syllabus_url = prev.syllabus_url
            course.syllabus_hash = prev.syllabus_hash
            fresh_keys.add(key)
            continue
        if abs_desc not in seen_urls:
            seen_urls.add(abs_desc)
            urls_to_fetch.append(abs_desc)

    return urls_to_fetch, fresh_keys


async def enrich_courses_with_descriptions_and_syllabi(
    client: BounScraperClient,
    courses: list[Course],
    *,
    existing_syllabi_by_url: dict[str, CourseSyllabus] | None = None,
    existing_syllabi_loader: Callable[[list[str]], Awaitable[dict[str, CourseSyllabus]]] | None = None,
    previous_courses_by_key: dict[tuple[str, str, str], Course] | None = None,
    concurrency: int = 10,
    external_client: httpx.AsyncClient | None = None,
    max_syllabus_bytes: int = MAX_SYLLABUS_BYTES,
    desc_refresh_hours: int = 0,
    verified_urls_out: list[str] | None = None,
) -> tuple[list[Course], list[CourseSyllabus]]:
    """Follow Desc. links and syllabus downloads for courses, returning updated syllabi.

    - Deduplicates requests by desc_url and syllabus_url.
    - Optionally skips recently verified unchanged desc_url/syllabus pairs (desc_refresh_hours).
    - Loads cached syllabus metadata lazily strictly for URLs needed by this batch.
    - Uses conditional HTTP headers (ETag / Last-Modified) and SHA-256 checks so
      unchanged PDFs are never re-parsed or rewritten to SQLite on consecutive scrapes.
    """
    if not courses:
        return courses, []

    existing_syllabi: dict[str, CourseSyllabus] = dict(existing_syllabi_by_url or {})
    prev_by_key = previous_courses_by_key or {}
    sem = asyncio.Semaphore(max(1, concurrency))

    if desc_refresh_hours > 0 and existing_syllabi_loader is not None:
        prior_urls = list(dict.fromkeys(c.syllabus_url for c in prev_by_key.values() if c.syllabus_url))
        missing_prior = [u for u in prior_urls if u not in existing_syllabi]
        if missing_prior:
            existing_syllabi.update(await existing_syllabi_loader(missing_prior))

    unique_desc_urls, fresh_keys = _partition_fresh_desc_courses(
        client.base_url, courses, prev_by_key, existing_syllabi, desc_refresh_hours
    )
    if not unique_desc_urls:
        return courses, []

    desc_results, failed_desc_urls = await _fetch_desc_pages(client, unique_desc_urls, sem)
    stale_courses = [c for c in courses if (c.department, c.course_code, c.section) not in fresh_keys]
    unique_syllabus_urls = _apply_desc_links_to_courses(
        client.base_url, stale_courses, desc_results, failed_desc_urls, prev_by_key
    )
    if not unique_syllabus_urls:
        return courses, []

    if existing_syllabi_loader is not None:
        missing_urls = [u for u in unique_syllabus_urls if u not in existing_syllabi]
        if missing_urls:
            existing_syllabi.update(await existing_syllabi_loader(missing_urls))

    owns_ext = external_client is None
    ext_client = external_client or httpx.AsyncClient(timeout=15.0, follow_redirects=False)
    try:
        fetched_syllabi, dirty_urls, failed_syl_urls = await _fetch_syllabus_batch(
            client=client,
            ext_client=ext_client,
            unique_syllabus_urls=unique_syllabus_urls,
            existing_syllabi=existing_syllabi,
            sem=sem,
            resolve_dns=owns_ext,
            max_syllabus_bytes=max_syllabus_bytes,
            verified_urls_out=verified_urls_out,
        )
    finally:
        if owns_ext:
            await ext_client.aclose()

    updated_syllabi = _reconcile_course_syllabi(
        stale_courses, fetched_syllabi, dirty_urls, failed_syl_urls, prev_by_key, existing_syllabi
    )
    return courses, updated_syllabi


def _collect_dept_pages(
    index_htmls: list[str | None],
) -> list[tuple[str, str]]:
    """Collect deduplicated (lang, dept_url) pairs across catalog index pages."""
    dept_pages: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for (lang, _idx_url), html in zip(CATALOG_INDEX_SOURCES, index_htmls):
        if not html:
            continue
        for _label, dept_url in parse_catalog_index(html, base_url=CATALOG_BASE_URL):
            if dept_url not in seen_urls:
                seen_urls.add(dept_url)
                dept_pages.append((lang, dept_url))
    return dept_pages


_TR_DIACRITIC_RE = re.compile(r"[çğıİöşüÇĞÖŞÜ]")
_WORD_RE = re.compile(r"[a-zA-ZçğıİöşüÇĞÖŞÜ]+")
_TR_CATALOG_STOPWORDS: frozenset[str] = frozenset(
    {
        "ve", "ile", "bir", "bu", "ders", "dersi", "dersin", "dersinde", "dersinin",
        "için", "icin", "olan", "olarak", "üzerine", "uzerine", "hakkında", "hakkinda",
        "temel", "kavramlar", "kavramları", "yöntemler", "yontemler", "uygulamaları",
        "uygulamalari", "analizi", "giriş", "giris", "konuları", "konulari", "kapsar",
        "incelenir", "öğretilir", "ogretilir", "amaçlanır", "amaclanir", "kuramı", "kurami",
        "tarihi", "türk", "turk", "türkiye", "turkiye", "akts", "genel", "kimya", "fizik",
        "matematik", "bilgisayar", "programlama", "mühendislik", "muhendislik", "yapıları",
        "yapilari", "sistemleri", "yönetimi", "yonetimi", "ekonomi", "tarih", "edebiyat",
    }
)
_EN_CATALOG_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "of", "and", "in", "to", "a", "an", "for", "with", "on", "is", "are",
        "this", "course", "introduction", "general", "students", "topics", "include",
        "including", "focuses", "covers", "concepts", "methods", "analysis", "theory",
        "design", "systems", "principles", "applications", "management", "data", "from",
        "by", "that", "as", "its", "their", "will", "be", "through", "between", "such",
        "basic", "advanced", "modern", "problems", "models", "techniques", "emphasis",
        "prerequisites", "prerequisite", "structure", "science", "engineering", "chemistry",
        "physics", "mathematics", "history", "literature", "economics", "psychology",
        "computation", "computing", "programming", "algorithms", "networks", "information",
        "technology", "infrastructures", "laboratory", "seminar", "special", "studies",
        "language", "research", "project", "software", "hardware", "statistical", "probability",
    }
)


def _looks_like_english_catalog_text(text: str) -> bool:
    """Return True when catalog text is clearly English rather than Turkish."""
    if not text:
        return False
    tr_diacritics = len(_TR_DIACRITIC_RE.findall(text))
    words = _WORD_RE.findall(text.lower())
    if not words:
        return False
    tr_hits = sum(1 for w in words if w in _TR_CATALOG_STOPWORDS)
    en_hits = sum(1 for w in words if w in _EN_CATALOG_STOPWORDS)
    if tr_hits > 0:
        return False
    if tr_diacritics == 0:
        return en_hits >= 2
    return en_hits >= 5 and en_hits >= tr_diacritics * 3


def _merge_catalog_htmls(
    dept_pages: list[tuple[str, str]],
    dept_htmls: list[str | None],
) -> dict[str, dict[str, str]]:
    """Parse department catalog pages and merge EN/TR records by normalized course_code."""
    merged: dict[str, dict[str, str]] = {}
    for (lang, dept_url), html in zip(dept_pages, dept_htmls):
        if not html:
            continue
        for norm_code, display_code, title, full_text in parse_catalog_descriptions(html):
            bucket = merged.setdefault(
                norm_code,
                {
                    "display_code": display_code,
                    "title": title,
                    "en_url": "",
                    "tr_url": "",
                    "en_text": "",
                    "tr_text": "",
                },
            )
            if not bucket["display_code"] and display_code:
                bucket["display_code"] = display_code
            if not bucket["title"] and title:
                bucket["title"] = title
            effective_lang = (
                "en"
                if lang == "tr" and _looks_like_english_catalog_text(full_text)
                else lang
            )
            if full_text and not bucket[f"{effective_lang}_text"]:
                bucket[f"{effective_lang}_text"] = full_text
                bucket[f"{effective_lang}_url"] = dept_url
    return merged


def _build_catalog_descriptions(
    existing: dict[str, CatalogDescription],
    merged: dict[str, dict[str, str]],
    verified_codes_out: list[str] | None = None,
) -> dict[str, CatalogDescription]:
    """Merge newly parsed catalog entries onto prior descriptions and record verified codes."""
    if verified_codes_out is not None and merged:
        verified_codes_out.extend(merged.keys())

    now_iso = datetime.now(UTC).isoformat()
    result: dict[str, CatalogDescription] = dict(existing)
    for norm_code, bucket in merged.items():
        prior = existing.get(norm_code)
        prior_en_text = prior.en_text if prior else ""
        prior_en_url = prior.en_url if prior else ""
        prior_tr_text = prior.tr_text if prior else ""
        prior_tr_url = prior.tr_url if prior else ""
        if prior_tr_text and _looks_like_english_catalog_text(prior_tr_text):
            if not prior_en_text:
                prior_en_text = prior_tr_text
                prior_en_url = prior_en_url or prior_tr_url
            prior_tr_text = ""
            prior_tr_url = ""

        en_text = bucket["en_text"] or prior_en_text
        tr_text = bucket["tr_text"] or prior_tr_text
        en_url = bucket["en_url"] or prior_en_url
        tr_url = bucket["tr_url"] or prior_tr_url
        canonical = en_text or tr_text
        content_hash = _compute_catalog_hash(en_text, tr_text)
        result[norm_code] = CatalogDescription(
            course_code=norm_code,
            display_code=bucket["display_code"] or (prior.display_code if prior else norm_code),
            title=bucket["title"] or (prior.title if prior else ""),
            en_url=en_url,
            tr_url=tr_url,
            en_text=en_text,
            tr_text=tr_text,
            canonical_text=canonical,
            content_hash=content_hash,
            updated_at=prior.updated_at if (prior and prior.content_hash == content_hash) else now_iso,
        )
    return result


async def _get_catalog_hop(
    client: httpx.AsyncClient,
    current_url: str,
    pinned_ips: list[str],
    *,
    resolve_dns: bool,
) -> httpx.Response:
    """Execute one catalog GET hop pinned to validated IPs with ConnectError fallback."""
    targets: list[str | None] = list(pinned_ips) if (resolve_dns and pinned_ips) else [None]
    for idx, pinned_ip in enumerate(targets):
        target_url, pin_headers, extensions = _build_pinned_target(current_url, pinned_ip)
        get_kwargs: dict[str, Any] = {"follow_redirects": False}
        if pin_headers:
            get_kwargs["headers"] = pin_headers
        if extensions:
            get_kwargs["extensions"] = extensions
        try:
            return await client.get(target_url, **get_kwargs)
        except httpx.ConnectError:
            if idx + 1 < len(targets):
                continue
            raise
    raise ValueError(f"No target IP available for {current_url}")


async def _fetch_catalog_text(
    client: httpx.AsyncClient,
    url: str,
    sem: asyncio.Semaphore,
    *,
    resolve_dns: bool,
) -> str | None:
    """Fetch a catalog HTML page with SSRF validation, IP pinning, and redirect limits."""
    async with sem:
        try:
            current_url, pinned_ips = await resolve_and_validate_url(url, resolve_dns=resolve_dns)
            for _ in range(MAX_EXTERNAL_REDIRECTS + 1):
                resp = await _get_catalog_hop(
                    client, current_url, pinned_ips, resolve_dns=resolve_dns
                )
                if resp.status_code in _REDIRECT_STATUS_CODES:
                    location = resp.headers.get("location")
                    if not location:
                        return None
                    next_url = urllib.parse.urljoin(current_url, location.strip())
                    current_url, pinned_ips = await resolve_and_validate_url(
                        next_url, resolve_dns=resolve_dns
                    )
                    continue
                if resp.status_code >= 400:
                    logger.warning("Catalog page %s returned HTTP %s", current_url, resp.status_code)
                    return None
                return resp.text
            logger.warning("Catalog page %s exceeded max redirects", url)
            return None
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Failed fetching catalog URL %s: %s", url, exc)
            return None


async def crawl_university_catalog(
    *,
    existing_catalog_by_code: dict[str, CatalogDescription] | None = None,
    http_client: httpx.AsyncClient | None = None,
    concurrency: int = 5,
    timeout: float = 15.0,
    verified_codes_out: list[str] | None = None,
) -> dict[str, CatalogDescription]:
    """Crawl EN and TR undergraduate & graduate Boğaziçi catalog pages and merge by course_code."""
    existing = dict(existing_catalog_by_code or {})
    sem = asyncio.Semaphore(max(1, concurrency))
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    try:
        index_htmls = await _gather_tasks_with_cleanup(
            [_fetch_catalog_text(client, url, sem, resolve_dns=owns_client) for _, url in CATALOG_INDEX_SOURCES]
        )
        dept_pages = _collect_dept_pages(list(index_htmls))
        dept_htmls = await _gather_tasks_with_cleanup(
            [_fetch_catalog_text(client, dept_url, sem, resolve_dns=owns_client) for _, dept_url in dept_pages]
        )
        merged = _merge_catalog_htmls(dept_pages, list(dept_htmls))
    finally:
        if owns_client:
            await client.aclose()

    return _build_catalog_descriptions(existing, merged, verified_codes_out)


def attach_catalog_hashes(
    courses: list[Course],
    catalog_by_code: dict[str, CatalogDescription],
    *,
    previous_courses_by_key: dict[tuple[str, str, str], Course] | None = None,
) -> None:
    """Populate Course.catalog_hash from merged catalog descriptions (preserving prior on miss)."""
    prev_by_key = previous_courses_by_key or {}
    for course in courses:
        norm_code = normalize_course_code(course.course_code)
        cat = catalog_by_code.get(norm_code)
        if cat is not None:
            course.catalog_hash = cat.content_hash
        elif not course.catalog_hash:
            prev = prev_by_key.get((course.department, course.course_code, course.section))
            if prev is not None and prev.catalog_hash:
                course.catalog_hash = prev.catalog_hash
