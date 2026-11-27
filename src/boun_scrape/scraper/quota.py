"""Live quota scraper service with in-memory TTL caching and concurrent batch fetching."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Self

from boun_scrape.config import Settings, get_settings
from boun_scrape.domain.models import QuotaRecord
from boun_scrape.scraper.client import (
    BounScraperClient,
    RecaptchaBlockedError,
    SessionExpiredError,
)
from boun_scrape.scraper.parser import parse_quota_from_html

logger = logging.getLogger(__name__)


def _consume_future_exception(fut: asyncio.Future[list[QuotaRecord]]) -> None:
    """Mark shared singleflight Future exceptions retrieved when no waiters remain."""
    if not fut.cancelled():
        fut.exception()


def format_course_key(abbr: str, code: str, section: str) -> str:
    """Format a canonical composite course identifier (e.g. 'CMPE 150.01')."""
    abbr_clean = abbr.strip().upper()
    code_clean = code.strip().upper()
    sec_clean = section.strip()

    if code_clean.startswith(abbr_clean):
        base = code_clean
    else:
        base = f"{abbr_clean} {code_clean}".strip()

    if sec_clean:
        return f"{base}.{sec_clean}"
    return base


@dataclass(slots=True, kw_only=True)
class _QuotaCacheEntry:
    """Internal cache entry with timestamp and parsed quota records."""

    timestamp: float
    records: list[QuotaRecord]


class QuotaService:
    """Service for fetching real-time course quota information with TTL caching."""

    def __init__(
        self,
        client: BounScraperClient | None = None,
        ttl_seconds: float = 30.0,
        quota_url: str | None = None,
        max_cache_size: int = 2000,
        settings: Settings | None = None,
    ) -> None:
        cfg = settings or get_settings()
        self.ttl_seconds = ttl_seconds
        self.max_cache_size = max_cache_size
        self.quota_url = quota_url or f"{cfg.quota_url.rstrip('/')}/scripts/quotasearch.asp"

        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = BounScraperClient(settings=cfg)
            self._owns_client = True

        self._cache: dict[str, _QuotaCacheEntry] = {}
        self._inflight: dict[str, asyncio.Future[list[QuotaRecord]]] = {}
        self._lock = asyncio.Lock()

    @property
    def client(self) -> BounScraperClient:
        """Access the underlying scraper client."""
        return self._client

    @property
    def cache_size(self) -> int:
        """Return the count of distinct cached quota queries."""
        return len(self._cache)

    def clear_cache(self) -> None:
        """Purge all cached quota records."""
        self._cache.clear()

    def _make_cache_key(self, term: str, abbr: str, code: str, section: str) -> str:
        return f"{term.strip()}:{abbr.strip().upper()}:{code.strip().upper()}:{section.strip()}"

    def _read_fresh_cache_unlocked(self, cache_key: str, now: float) -> list[QuotaRecord] | None:
        entry = self._cache.get(cache_key)
        if entry is not None and (now - entry.timestamp) < self.ttl_seconds:
            self._cache[cache_key] = self._cache.pop(cache_key)
            return list(entry.records)
        return None

    async def _acquire_inflight_leader(
        self, cache_key: str, bypass_cache: bool, now: float
    ) -> tuple[bool, asyncio.Future[list[QuotaRecord]] | None, list[QuotaRecord] | None]:
        if bypass_cache:
            return True, None, None
        loop = asyncio.get_running_loop()
        async with self._lock:
            cached = self._read_fresh_cache_unlocked(cache_key, now)
            if cached is not None:
                return False, None, cached
            if cache_key in self._inflight:
                return False, self._inflight[cache_key], None
            fut: asyncio.Future[list[QuotaRecord]] = loop.create_future()
            fut.add_done_callback(_consume_future_exception)
            self._inflight[cache_key] = fut
            return True, fut, None

    def _store_cache_entry_unlocked(self, cache_key: str, records: list[QuotaRecord]) -> None:
        if (
            self.max_cache_size
            and len(self._cache) >= self.max_cache_size
            and cache_key not in self._cache
        ):
            oldest = next(iter(self._cache))
            del self._cache[oldest]
        self._cache.pop(cache_key, None)
        self._cache[cache_key] = _QuotaCacheEntry(timestamp=time.monotonic(), records=records)

    async def _resolve_inflight_failure(
        self, fut: asyncio.Future[list[QuotaRecord]] | None, exc: BaseException
    ) -> None:
        if fut is None:
            return
        async with self._lock:
            if fut.done():
                return
            if isinstance(exc, asyncio.CancelledError):
                fut.cancel()
            else:
                fut.set_exception(exc)

    async def _release_inflight(
        self, cache_key: str, fut: asyncio.Future[list[QuotaRecord]] | None
    ) -> None:
        if fut is None:
            return
        async with self._lock:
            if self._inflight.get(cache_key) is fut:
                del self._inflight[cache_key]

    async def fetch_quota(
        self,
        term: str,
        abbr: str,
        code: str,
        section: str,
        bypass_cache: bool = False,
    ) -> list[QuotaRecord]:
        """Fetch quota records for a specific course section."""
        cache_key = self._make_cache_key(term, abbr, code, section)
        now = time.monotonic()

        is_leader, fut, cached = await self._acquire_inflight_leader(cache_key, bypass_cache, now)
        if cached is not None:
            return cached
        if not is_leader and fut is not None:
            return list(await asyncio.shield(fut))

        try:
            clean_abbr = abbr.strip().upper()
            query_code = re.sub(r"^[A-Z]+\s*", "", code.strip().upper()).strip()
            params = {
                "donem": term.strip(),
                "abbr": clean_abbr,
                "code": query_code,
                "section": section.strip(),
            }
            response = await self._client.get(self.quota_url, params=params)
            records = parse_quota_from_html(response.text)

            async with self._lock:
                self._store_cache_entry_unlocked(cache_key, records)
                if fut is not None and not fut.done():
                    fut.set_result(records)
            return list(records)
        except BaseException as exc:
            await self._resolve_inflight_failure(fut, exc)
            raise
        finally:
            await self._release_inflight(cache_key, fut)

    async def fetch_batch_quotas(
        self,
        items: list[tuple[str, str, str, str]],
        concurrency: int = 5,
        bypass_cache: bool = False,
    ) -> dict[str, list[QuotaRecord]]:
        """Fetch quota records for multiple courses concurrently.

        Args:
            items: List of (term, abbr, code, section) tuples.
            concurrency: Maximum number of concurrent network requests.
            bypass_cache: If True, bypass in-memory cache.

        Returns:
            Dictionary mapping canonical course key (e.g. 'CMPE 150.01') to quota records.
        """
        if not items:
            return {}

        sem = asyncio.Semaphore(max(1, concurrency))

        async def _fetch_single(
            term: str, abbr: str, code: str, section: str
        ) -> list[QuotaRecord]:
            async with sem:
                return await self.fetch_quota(
                    term=term,
                    abbr=abbr,
                    code=code,
                    section=section,
                    bypass_cache=bypass_cache,
                )

        unique_items: list[tuple[str, tuple[str, str, str, str]]] = []
        seen_keys: set[str] = set()
        for item in items:
            key = format_course_key(item[1], item[2], item[3])
            if key not in seen_keys:
                seen_keys.add(key)
                unique_items.append((key, item))

        results = await asyncio.gather(
            *[_fetch_single(*item) for _, item in unique_items],
            return_exceptions=True,
        )

        output: dict[str, list[QuotaRecord]] = {}
        for (key, _), result in zip(unique_items, results):
            if isinstance(result, (asyncio.CancelledError, RecaptchaBlockedError, SessionExpiredError)):
                raise result
            if isinstance(result, BaseException):
                logger.warning("Batch quota lookup failed for %s: %s", key, result)
                output[key] = []
                continue
            output[key] = result
        return output

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close underlying HTTP client if owned by this service."""
        if self._owns_client:
            await self._client.aclose()
