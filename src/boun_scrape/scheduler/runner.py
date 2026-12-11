"""Background scheduler for periodic scraping, delta tracking, and downstream distribution."""

import asyncio
import contextvars
import logging
import re
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
import uuid
from zoneinfo import ZoneInfo

import croniter
import httpx

from boun_scrape.config import Settings, get_settings
from boun_scrape.domain.events import ChangeType, CourseDeltaEvent
from boun_scrape.domain.models import (
    Course,
    DepartmentStatus,
    QuotaRecord,
    RunStatus,
    SchedulerCycleState,
    SchedulerDaemonState,
    ScrapeRunSummary,
    compute_run_status,
)
from boun_scrape.feeds.webhooks import WebhookDispatcher
from boun_scrape.pipeline.delta import compute_deltas
from boun_scrape.pipeline.exporter import _sanitize_term, generate_all_exports, prune_old_exports
from boun_scrape.scraper.client import BounScraperClient
from boun_scrape.scraper.enrichment import (
    _is_iso_fresh,
    attach_catalog_hashes,
    crawl_university_catalog,
    enrich_courses_with_descriptions_and_syllabi,
)
from boun_scrape.scraper.flow import (
    TermScrapeResult,
    discover_terms,
    fetch_semester_page,
    scrape_term_pipeline,
)
from boun_scrape.scraper.quota import QuotaService, format_course_key
from boun_scrape.storage.database import DatabaseManager
from boun_scrape.storage.repository import CourseRepository

logger = logging.getLogger(__name__)

_ALL_TERMS_CYCLE_SCOPE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_all_terms_cycle_scope", default=False
)

_ISTANBUL_TZ = ZoneInfo("Europe/Istanbul")
_TERM_ID_RE = re.compile(r"^(\d{4})(?:[/-](\d{4}))?-(\d)$")
_OFFICIAL_TERM_BOUNDS: dict[str, tuple[date, date]] = {
    "2024-2025-1": (date(2024, 9, 23), date(2024, 12, 20)),
    "2024-2025-2": (date(2025, 2, 10), date(2025, 5, 16)),
    "2024-2025-3": (date(2025, 6, 24), date(2025, 8, 11)),
    "2025-2026-1": (date(2025, 9, 22), date(2025, 12, 19)),
    "2025-2026-2": (date(2026, 2, 9), date(2026, 5, 15)),
    "2025-2026-3": (date(2026, 6, 24), date(2026, 8, 12)),
    "2026-2027-1": (date(2026, 9, 21), date(2026, 12, 11)),
    "2026-2027-2": (date(2027, 1, 18), date(2027, 4, 22)),
    "2026-2027-3": (date(2027, 6, 30), date(2027, 8, 10)),
}


def resolve_term_date_range(term_id: str | None) -> tuple[date, date] | None:
    """Resolve Istanbul academic calendar `(start_date, end_date)` for a term string."""
    if not term_id:
        return None
    clean = term_id.strip().replace("/", "-")
    if clean in _OFFICIAL_TERM_BOUNDS:
        return _OFFICIAL_TERM_BOUNDS[clean]

    match = _TERM_ID_RE.fullmatch(clean)
    if not match:
        return None
    start_yr = int(match.group(1))
    second_yr = int(match.group(2)) if match.group(2) else None
    sem = int(match.group(3))
    cal_yr = second_yr if (second_yr is not None and sem >= 2) else start_yr

    if sem == 2:
        anchor = date(cal_yr, 2, 9)
        monday = 9 + ((0 - anchor.weekday()) % 7)
        return (date(cal_yr, 2, monday), date(cal_yr, 5, 15))
    if sem == 3:
        anchor = date(cal_yr, 6, 22)
        monday = 22 + ((0 - anchor.weekday()) % 7)
        return (date(cal_yr, 6, monday), date(cal_yr, 8, 12))
    anchor = date(start_yr, 9, 18)
    monday = 18 + ((0 - anchor.weekday()) % 7)
    return (date(start_yr, 9, monday), date(start_yr, 12, 20))


def select_active_term(
    terms: Sequence[str],
    *,
    today: date | None = None,
    scheduled_terms: set[str] | None = None,
) -> str:
    """Select the active in-session academic term (Istanbul time) from candidate terms.

    Prefers an in-session term (`start <= today <= end`). During inter-semester breaks,
    prefers the nearest upcoming term when it already has scheduled offerings (or when
    no scheduled_terms metadata is available), otherwise retains the most recent term
    with scheduled offerings so future stub terms (e.g. `2026/2027-3` with 4 courses)
    are never targeted over the active offering term.
    """
    if not terms:
        raise ValueError("terms must be non-empty")
    ref_date = today or datetime.now(_ISTANBUL_TZ).date()
    dated = [
        (tid, bounds[0], bounds[1])
        for tid in terms
        if (bounds := resolve_term_date_range(tid)) is not None
    ]
    if not dated:
        return terms[0]

    in_session = [entry for entry in dated if entry[1] <= ref_date <= entry[2]]
    if in_session:
        return max(in_session, key=lambda item: item[1])[0]

    upcoming = sorted(
        (entry for entry in dated if entry[1] > ref_date),
        key=lambda item: item[1],
    )
    if upcoming:
        nearest_upcoming = upcoming[0][0]
        if not scheduled_terms or nearest_upcoming in scheduled_terms:
            return nearest_upcoming
        recent_scheduled = [
            entry for entry in dated if entry[2] < ref_date and entry[0] in scheduled_terms
        ]
        if recent_scheduled:
            return max(recent_scheduled, key=lambda item: item[2])[0]
        return nearest_upcoming

    return max(dated, key=lambda item: item[2])[0]


def _parse_utc_timestamp(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _extract_run_timestamp(run: ScrapeRunSummary | None) -> datetime | None:
    """Return the most recent valid UTC timestamp from a persisted ScrapeRunSummary."""
    if not isinstance(run, ScrapeRunSummary):
        return None
    return _parse_utc_timestamp(run.completed_at) or _parse_utc_timestamp(run.started_at)


class ScrapeSchedulerError(Exception):
    """Base exception for scheduler execution errors."""


class ScrapeAlreadyRunningError(ScrapeSchedulerError):
    """Raised when a scrape cycle is triggered while another is currently active."""


class ScrapeScheduler:
    """Orchestrates periodic scrape cycles, delta generation, persistence, and feeds."""

    def __init__(
        self,
        interval_seconds: int = 3600,
        cron_expression: str | None = None,
        client: BounScraperClient | None = None,
        repository: CourseRepository | None = None,
        webhook_dispatcher: WebhookDispatcher | None = None,
        export_dir: str | Path = "exports",
        default_term: str | None = None,
        settings: Settings | None = None,
        catalog_client: httpx.AsyncClient | None = None,
        enable_catalog_crawl: bool | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.interval_seconds = interval_seconds
        if cron_expression is not None and cron_expression.strip():
            stripped_cron = cron_expression.strip()
            if not croniter.croniter.is_valid(stripped_cron):
                raise ValueError(f"Invalid cron expression: '{stripped_cron}'")
            self.cron_expression = stripped_cron
        else:
            self.cron_expression = None
        self.default_term = default_term
        self.export_dir = Path(export_dir)

        # Scraper client
        if client is not None:
            self.client = client
            self._owns_client = False
        else:
            self.client = BounScraperClient(settings=self.settings)
            self._owns_client = True
        self.catalog_client = catalog_client
        self._enable_catalog_crawl = (
            enable_catalog_crawl
            if enable_catalog_crawl is not None
            else (catalog_client is not None or self._owns_client)
        )

        self.quota_service = QuotaService(client=self.client, settings=self.settings)

        # Repository
        if repository is not None:
            self.repository = repository
        else:
            db_mgr = DatabaseManager(self.settings.db_path)
            db_mgr.init_db()
            self.repository = CourseRepository(db_mgr)

        # Webhook dispatcher
        self.webhook_dispatcher = webhook_dispatcher

        # Explicit lifecycle state machines (daemon & cycle)
        self._daemon_state: SchedulerDaemonState = SchedulerDaemonState.STOPPED
        self._cycle_state: SchedulerCycleState = SchedulerCycleState.IDLE
        self._pending_launch: bool = False
        self._task: asyncio.Task[None] | None = None
        self._wake_event: asyncio.Event = asyncio.Event()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._cycle_lock = asyncio.Lock()
        self._all_terms_lock = asyncio.Lock()
        self._last_run_summary: ScrapeRunSummary | None = None
        self._last_run_time: datetime | None = None
        self._next_run_time: datetime | None = None
        self._run_count: int = 0
        self._current_progress: dict[str, Any] | None = None
        self._last_cookies_stat: tuple[int, int] | None = self._get_cookies_stat()
        self._hydrate_last_run_from_repo()

    def _get_cookies_stat(self) -> tuple[int, int] | None:
        """Return (st_mtime_ns, st_size) for client's cookies_path if it is a regular file."""
        cookies_path = getattr(self.client, "cookies_path", None)
        if not isinstance(cookies_path, (str, Path)) or not cookies_path:
            return None
        path = Path(cookies_path)
        try:
            if path.is_file():
                st = path.stat()
                return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        return None

    def _maybe_reload_cookies(self) -> None:
        """Reload client cookies from disk when cookies_path changed since last check."""
        current_stat = self._get_cookies_stat()
        if current_stat != self._last_cookies_stat:
            reload_fn = getattr(self.client, "reload_cookies", None)
            if callable(reload_fn):
                reload_fn()
                logger.info("Reloaded session cookies after cookies_path change on disk")
            self._last_cookies_stat = self._get_cookies_stat()

    def _apply_persisted_run(self, latest: ScrapeRunSummary | None) -> bool:
        """Advance in-memory last-run telemetry when a persisted run is newer."""
        persisted_ts = _extract_run_timestamp(latest)
        if persisted_ts is None:
            return False
        if self._last_run_time is None or persisted_ts > self._last_run_time:
            self._last_run_time = persisted_ts
            self._last_run_summary = latest
            return True
        return False

    def _hydrate_last_run_from_repo(self) -> None:
        """Seed last-run metadata from persisted history so restarts retain schedule cadence."""
        try:
            latest = self.repository.get_latest_run()
        except Exception:
            logger.debug("Skipping initial last-run hydration: repository read failed", exc_info=True)
            return
        self._apply_persisted_run(latest)

    @property
    def is_running(self) -> bool:
        """Indicate whether the periodic background scheduler loop is currently active."""
        return (
            self._daemon_state == SchedulerDaemonState.RUNNING
            and self._task is not None
            and not self._task.done()
        )

    @property
    def is_scraping(self) -> bool:
        """Indicate whether a scrape cycle is starting or currently executing."""
        return (
            self._pending_launch
            or self._cycle_state == SchedulerCycleState.SCRAPING
            or self._cycle_lock.locked()
            or self._all_terms_lock.locked()
        )

    def get_status(self) -> dict[str, Any]:
        """Return the current scheduler operational status and metrics."""
        summary_dict = (
            asdict(self._last_run_summary) if self._last_run_summary else None
        )
        if summary_dict and isinstance(summary_dict.get("status"), RunStatus):
            summary_dict["status"] = summary_dict["status"].value

        return {
            "is_running": self.is_running,
            "is_scraping": self.is_scraping,
            "interval_seconds": self.interval_seconds,
            "cron_expression": self.cron_expression,
            "default_term": self.default_term,
            "run_count": self._run_count,
            "last_run_time": (
                self._last_run_time.isoformat() if self._last_run_time else None
            ),
            "next_run_time": (
                self._next_run_time.isoformat() if self._next_run_time else None
            ),
            "last_run_summary": summary_dict,
            "current_progress": self._current_progress,
        }

    def update_config(
        self,
        interval_seconds: int | None = None,
        cron_expression: str | None = None,
        default_term: str | None = None,
    ) -> None:
        """Update scheduler timing or default term, restarting loop if running."""
        if interval_seconds is not None:
            self.interval_seconds = interval_seconds
        if cron_expression is not None:
            stripped_cron = cron_expression.strip() if cron_expression.strip() else None
            if stripped_cron and not croniter.croniter.is_valid(stripped_cron):
                raise ValueError(f"Invalid cron expression: '{stripped_cron}'")
            self.cron_expression = stripped_cron
        if default_term is not None:
            self.default_term = default_term.strip() if default_term.strip() else None

        if self.is_running:
            self._wake_event.set()

    async def _resolve_target_term(
        self, requested_term: str | None
    ) -> tuple[str, dict[str, str] | None]:
        """Resolve active academic term and optionally return prefetched ASP.NET ViewState."""
        target_term = requested_term or self.default_term
        if target_term:
            return target_term, None

        try:
            vs_dict, discovered = await fetch_semester_page(self.client)
        except Exception as exc:
            logger.warning("discover_terms failed: %s. Falling back to cached terms.", exc)
            vs_dict, discovered = {}, []

        scheduled_terms = await asyncio.to_thread(
            self.repository.get_terms_with_scheduled_offerings
        )

        if discovered:
            selected = select_active_term(discovered, scheduled_terms=scheduled_terms)
            return selected, vs_dict or None

        cached_terms = await asyncio.to_thread(self.repository.get_terms)
        if cached_terms:
            selected = select_active_term(cached_terms, scheduled_terms=scheduled_terms)
            logger.info("Using active cached term: %s", selected)
            return selected, None

        raise ScrapeSchedulerError(
            "No academic terms discovered from portal or cached in database."
        )

    async def _should_crawl_catalog(self, crawl_catalog: bool, respect_freshness_ttl: bool) -> bool:
        """Determine whether to crawl university catalog pages for this cycle."""
        if not (crawl_catalog and self.settings.scrape_catalog and self._enable_catalog_crawl):
            return False
        if not respect_freshness_ttl:
            return True
        refresh_hours = getattr(self.settings, "catalog_refresh_hours", 168)
        if refresh_hours <= 0:
            return True
        latest_updated = await asyncio.to_thread(self.repository.get_catalog_last_updated_at)
        if _is_iso_fresh(latest_updated, refresh_hours):
            logger.info(
                "Skipping university catalog crawl (fresh within %dh TTL; latest=%s)",
                refresh_hours,
                latest_updated,
            )
            return False
        return True

    def _quarantine_collapsed_departments(
        self,
        target_term: str,
        result: TermScrapeResult,
        previous_courses: list[Course],
    ) -> None:
        """Quarantine active departments suffering catastrophic drop to prevent data purge."""
        new_counts: dict[str, int] = {}
        for c in result.courses:
            new_counts[c.department] = new_counts.get(c.department, 0) + 1
        prev_counts: dict[str, int] = {}
        for c in previous_courses:
            prev_counts[c.department] = prev_counts.get(c.department, 0) + 1

        for dept_code in list(result.succeeded_departments):
            prev_count = prev_counts.get(dept_code, 0)
            new_count = new_counts.get(dept_code, 0)
            is_collapsed = (
                (prev_count >= 1 and new_count == 0)
                or (prev_count >= 15 and new_count <= max(1, int(prev_count * 0.2)))
            )
            if is_collapsed:
                logger.error(
                    "Collapse quarantine triggered for department %s in term %s: "
                    "had %d courses in DB, scraped %d. Quarantining department to prevent data purge.",
                    dept_code,
                    target_term,
                    prev_count,
                    new_count,
                )
                result.quarantined_departments.append(dept_code)
                result.succeeded_departments.remove(dept_code)
                result.failed_departments.append(dept_code)

        if result.quarantined_departments:
            quarantined_set = set(result.quarantined_departments)
            result.courses = [c for c in result.courses if c.department not in quarantined_set]

    async def _scrape_and_compute_deltas(
        self,
        target_term: str,
        target_departments: list[str] | None,
        skip_already_scraped: bool,
        run_id: str,
        crawl_catalog: bool = True,
        prefetched_viewstate: dict[str, str] | None = None,
        respect_freshness_ttl: bool = False,
    ) -> tuple[TermScrapeResult, list[CourseDeltaEvent]]:
        """Run portal scraping pipeline and calculate delta events against prior successful term data."""
        self._current_progress = {"completed": 0, "total": 0, "department": None}

        def _on_department_progress(
            completed: int, total: int, dept: Any, courses: list
        ) -> None:
            self._current_progress = {
                "completed": completed,
                "total": total,
                "department": dept.code,
            }
            logger.info(
                "Scrape %s: department %s (%d/%d) — %d courses",
                run_id, dept.code, completed, total, len(courses),
            )

        cached_depts = await asyncio.to_thread(
            self.repository.get_departments, target_term, live_only=True
        )
        historical_depts = (
            None
            if cached_depts
            else await asyncio.to_thread(self.repository.get_known_departments)
        )
        completed_codes = (
            await asyncio.to_thread(self.repository.get_completed_department_codes, target_term)
            if skip_already_scraped
            else None
        )

        result = await scrape_term_pipeline(
            self.client,
            term=target_term,
            concurrency=self.settings.max_concurrency,
            progress_callback=_on_department_progress,
            cached_departments=cached_depts,
            target_departments=target_departments,
            skip_already_scraped=skip_already_scraped,
            completed_department_codes=completed_codes,
            prefetched_viewstate=prefetched_viewstate,
            historical_departments=historical_depts,
        )

        previous_courses = await asyncio.to_thread(self.repository.get_courses_by_term, target_term)
        prev_by_key = {(c.department, c.course_code, c.section): c for c in previous_courses}

        # Enrich courses with Desc. intermediate links, syllabus PDFs/text, and university catalog descriptions
        if any(c.desc_url for c in result.courses):
            async def _load_syllabi_meta(urls: list[str]) -> dict[str, Any]:
                return await asyncio.to_thread(
                    self.repository.get_syllabi_by_urls,
                    urls,
                    include_raw_bytes=False,
                    include_text=False,
                )

            desc_ttl = (
                getattr(self.settings, "desc_refresh_hours", 24)
                if respect_freshness_ttl
                else 0
            )
            verified_syllabus_urls: list[str] = []
            _, updated_syllabi = await enrich_courses_with_descriptions_and_syllabi(
                self.client,
                result.courses,
                existing_syllabi_loader=_load_syllabi_meta,
                previous_courses_by_key=prev_by_key,
                concurrency=self.settings.max_concurrency,
                desc_refresh_hours=desc_ttl,
                verified_urls_out=verified_syllabus_urls,
            )
            result.updated_syllabi = updated_syllabi
            result.verified_syllabus_urls = verified_syllabus_urls

        should_crawl_catalog = await self._should_crawl_catalog(crawl_catalog, respect_freshness_ttl)
        existing_catalog = await asyncio.to_thread(self.repository.get_catalog_descriptions)
        if should_crawl_catalog:
            verified_catalog_codes: list[str] = []
            catalog_map = await crawl_university_catalog(
                existing_catalog_by_code=existing_catalog,
                http_client=self.catalog_client,
                concurrency=self.settings.catalog_concurrency,
                timeout=self.settings.request_timeout,
                verified_codes_out=verified_catalog_codes,
            )
            result.catalog_descriptions = [
                desc
                for code, desc in catalog_map.items()
                if code not in existing_catalog
                or existing_catalog[code].content_hash != desc.content_hash
                or existing_catalog[code].title != desc.title
                or existing_catalog[code].en_url != desc.en_url
                or existing_catalog[code].tr_url != desc.tr_url
            ]
            if not result.catalog_descriptions and verified_catalog_codes:
                result.verified_catalog_codes = [
                    code for code in verified_catalog_codes if code in existing_catalog
                ]
        else:
            catalog_map = existing_catalog

        attach_catalog_hashes(
            result.courses,
            catalog_map,
            previous_courses_by_key=prev_by_key,
        )

        self._quarantine_collapsed_departments(target_term, result, previous_courses)

        succeeded_set = set(result.succeeded_departments)
        filtered_previous = [c for c in previous_courses if c.department in succeeded_set]

        raw_deltas = await asyncio.to_thread(
            compute_deltas,
            previous_courses=filtered_previous,
            current_courses=result.courses,
            run_id=run_id,
            term=target_term,
            scraped_departments=result.succeeded_departments,
        )

        is_active = await asyncio.to_thread(self.repository.is_active_term, target_term)
        if not is_active:
            deltas = [d for d in raw_deltas if d.change_type != ChangeType.REMOVED]
        else:
            deltas = raw_deltas

        return result, deltas

    async def _persist_cycle_data(
        self,
        target_term: str,
        result: TermScrapeResult,
        deltas: list[CourseDeltaEvent],
        run_id: str,
        *,
        is_full_discovery: bool = True,
    ) -> None:
        """Persist all artifacts of a scrape cycle atomically in a single DB transaction."""
        quarantined_set = set(result.quarantined_departments)
        failed_set = set(result.failed_departments)
        failed_statuses: list[tuple[str, int | None, DepartmentStatus, str | None]] = []
        for failed_dept in result.failed_departments:
            if failed_dept in quarantined_set:
                failed_statuses.append(
                    (
                        failed_dept,
                        None,
                        DepartmentStatus.QUARANTINED,
                        "Quarantined: upstream returned anomalous drop in courses for active department with existing catalog",
                    )
                )
            else:
                failed_statuses.append(
                    (
                        failed_dept,
                        0,
                        DepartmentStatus.FAILED,
                        "Crawl failed during pipeline execution",
                    )
                )

        if result.used_fallback_departments:
            departments_to_persist = [
                d
                for d in result.departments
                if result.department_course_counts.get((d.code, (d.bolum or "").strip()), 0) > 0
                or d.code in failed_set
            ]
            discovery_source = "fallback"
            replace_fallback = False
        else:
            departments_to_persist = result.departments
            discovery_source = "live"
            replace_fallback = is_full_discovery

        await asyncio.to_thread(
            self.repository.persist_scrape_cycle,
            term=target_term,
            departments=departments_to_persist,
            failed_statuses=failed_statuses,
            courses=result.courses,
            scraped_departments=result.succeeded_departments,
            syllabi=result.updated_syllabi,
            catalog_descriptions=result.catalog_descriptions,
            deltas=deltas,
            run_id=run_id,
            touched_syllabus_urls=result.verified_syllabus_urls,
            touched_catalog_codes=result.verified_catalog_codes,
            dept_bolum_counts=result.department_course_counts,
            discovery_source=discovery_source,
            replace_fallback=replace_fallback,
        )

    async def _capture_live_quotas_safe(
        self,
        target_term: str,
        current_courses: list[Course],
        run_id: str,
    ) -> None:
        """Fetch live course section quotas and persist bulk snapshots without aborting cycle on failure."""
        try:
            quota_items = [
                (target_term, c.department, c.course_code, c.section)
                for c in current_courses
            ]
            logger.info(
                "Scrape %s: capturing quota snapshots for %d course sections",
                run_id, len(quota_items),
            )
            quota_results = await self.quota_service.fetch_batch_quotas(
                quota_items, concurrency=self.settings.max_concurrency
            )
            quota_rows: list[tuple[str, str, str, QuotaRecord]] = []
            for c in current_courses:
                key = format_course_key(c.department, c.course_code, c.section)
                for record in quota_results.get(key, []):
                    quota_rows.append((target_term, c.course_code, c.section, record))
            if quota_rows:
                await asyncio.to_thread(self.repository.save_quota_snapshots_bulk, quota_rows)
            logger.info("Scrape %s: captured %d quota rows", run_id, len(quota_rows))
        except Exception:
            logger.exception("Scrape %s: quota capture failed (continuing, run not affected)", run_id)

    async def _prune_stale_data_safe(self, run_id: str) -> None:
        """Prune expired snapshots, deltas, scrape runs, and orphan syllabi safely."""
        try:
            quota_days = getattr(self.settings, "quota_retention_days", 30)
            delta_days = getattr(self.settings, "delta_retention_days", 90)
            run_days = getattr(self.settings, "run_retention_days", 90)
            counts = await asyncio.to_thread(
                self.repository.prune_stale_data,
                quota_days=quota_days,
                delta_days=delta_days,
                run_days=run_days,
                prune_orphan_syllabi=True,
            )
            if isinstance(counts, dict) and any(v > 0 for v in counts.values()):
                logger.info("Scrape %s: pruned stale data %s", run_id, counts)
        except Exception:
            logger.exception("Scrape %s: stale data pruning failed (continuing, run not affected)", run_id)

    def _term_exports_exist(self, term: str) -> bool:
        """Check whether all standard static artifact files already exist for a term."""
        safe_term = _sanitize_term(term)
        return all(
            (self.export_dir / name).is_file()
            for name in (
                f"courses_{safe_term}.json",
                f"courses_{safe_term}.csv",
                f"courses_{safe_term}.db",
                f"corpus_{safe_term}.json",
            )
        )

    async def _dispatch_artifacts_and_webhooks(
        self,
        target_term: str,
        summary: ScrapeRunSummary,
        courses: list[Course],
        deltas: list[CourseDeltaEvent],
        export: bool,
        dispatch_webhooks: bool,
        run_id: str,
        has_enrichment_updates: bool = False,
    ) -> None:
        """Generate static export files from persisted term state and trigger webhooks."""
        should_export = export and (
            bool(deltas) or has_enrichment_updates or not self._term_exports_exist(target_term)
        )
        if should_export:
            persisted_courses = await asyncio.to_thread(
                self.repository.get_courses_by_term, target_term
            )
            export_courses = persisted_courses if persisted_courses else courses
            syl_urls = list({c.syllabus_url for c in export_courses if c.syllabus_url})
            syllabi_by_url = (
                await asyncio.to_thread(
                    self.repository.get_syllabi_by_urls, syl_urls, include_raw_bytes=False
                )
                if syl_urls
                else {}
            )
            catalog_by_code = await asyncio.to_thread(self.repository.get_catalog_descriptions)
            await asyncio.to_thread(
                generate_all_exports,
                term=target_term,
                courses=export_courses,
                deltas=deltas,
                output_dir=self.export_dir,
                syllabi_by_url=syllabi_by_url,
                catalog_by_code=catalog_by_code,
                raw_syllabi_loader=lambda urls: self.repository.get_syllabi_by_urls(
                    urls, include_raw_bytes=True
                ),
            )
            logger.info("Scrape %s: exported artifacts to %s", run_id, self.export_dir)
            keep_n = self.settings.export_keep_last_n if self.settings else None
            await asyncio.to_thread(prune_old_exports, self.export_dir, keep_last_n=keep_n)
        elif export:
            logger.info("Scrape %s: skipping export rebuild (0 deltas and term artifacts exist)", run_id)

        if dispatch_webhooks and self.webhook_dispatcher is not None:
            await self._dispatch_webhooks_safe(deltas, target_term, summary, run_id)

    async def _dispatch_webhooks_safe(
        self,
        deltas: list[CourseDeltaEvent],
        target_term: str,
        summary: ScrapeRunSummary,
        run_id: str,
    ) -> None:
        """Dispatch delta and summary webhooks and log actual delivery outcomes."""
        assert self.webhook_dispatcher is not None
        try:
            outcomes: list[Any] = []
            if deltas:
                delta_res = await self.webhook_dispatcher.dispatch_deltas(deltas, term=target_term)
                if isinstance(delta_res, list):
                    outcomes.extend(delta_res)
            summary_res = await self.webhook_dispatcher.dispatch_run_summary(summary)
            if isinstance(summary_res, list):
                outcomes.extend(summary_res)

            failed = [r for r in outcomes if not getattr(r, "success", True)]
            if failed:
                detail = ", ".join(
                    f"{getattr(r, 'url', 'unknown')} ({getattr(r, 'error_message', None) or getattr(r, 'status_code', 'error')})"
                    for r in failed
                )
                log_fn = logger.error if len(failed) == len(outcomes) else logger.warning
                log_fn(
                    "Scrape %s: %d/%d webhook deliveries failed: %s",
                    run_id,
                    len(failed),
                    len(outcomes),
                    detail,
                )
            else:
                logger.info(
                    "Scrape %s: webhooks dispatched (%d/%d succeeded)",
                    run_id,
                    len(outcomes),
                    len(outcomes),
                )
        except Exception:
            logger.exception("Scrape %s: webhook dispatch failed (continuing, run not affected)", run_id)

    async def _save_terminal_run_safe(
        self, summary: ScrapeRunSummary, run_id: str, label: str
    ) -> None:
        """Persist terminal run status without masking the original error."""
        try:
            await asyncio.to_thread(self.repository.save_scrape_run, summary)
        except Exception:
            logger.exception("Scrape %s: failed to save %s run state", run_id, label)

    async def execute_scrape_cycle(
        self,
        term: str | None = None,
        export: bool = True,
        dispatch_webhooks: bool = True,
        capture_quota: bool = False,
        target_departments: list[str] | None = None,
        skip_already_scraped: bool = False,
        failed_only: bool = False,
        crawl_catalog: bool = True,
        respect_freshness_ttl: bool = False,
    ) -> ScrapeRunSummary:
        """Execute a full scrape cycle with delta detection, persistence, exports, and feeds.

        Args:
            term: Specific academic term (e.g. '2024/2025-1'). If None, discovers the latest term.
            export: If True, generate JSON, CSV, SQLite, and delta artifacts.
            dispatch_webhooks: If True, send events to configured webhook endpoints.
            capture_quota: If True, additionally capture a live quota snapshot for every
                scraped course section (rate-limit-sensitive against the registration
                portal — opt-in, default off).
            target_departments: Optional subset of department codes to scrape.
            skip_already_scraped: If True, skip departments that are already marked COMPLETED.
            failed_only: If True, only re-scrape departments marked FAILED/QUARANTINED.
            crawl_catalog: If True and enabled, crawl EN/TR university catalog pages.

        Returns:
            ScrapeRunSummary entity containing run metrics.
        """
        if self._cycle_lock.locked() or (
            self._all_terms_lock.locked() and not _ALL_TERMS_CYCLE_SCOPE.get()
        ):
            raise ScrapeAlreadyRunningError("A scrape cycle is already in progress.")

        async with self._cycle_lock:
            now_utc = datetime.now(timezone.utc)
            run_id = f"run_{int(now_utc.timestamp())}_{uuid.uuid4().hex[:6]}"
            started_at = now_utc.isoformat()

            summary = ScrapeRunSummary(
                run_id=run_id,
                term=term or self.default_term or "unresolved",
                status=RunStatus.RUNNING,
                started_at=started_at,
            )

            try:
                self._cycle_state = SchedulerCycleState.SCRAPING
                self._maybe_reload_cookies()
                await asyncio.to_thread(self.repository.save_scrape_run, summary)

                # 1. Target term resolution
                target_term, prefetched_vs = await self._resolve_target_term(term)
                summary.term = target_term
                logger.info("Scrape %s: resolved term %s", run_id, target_term)

                # 1b. If failed_only and target_departments is not specified, resolve failed departments
                effective_target_departments = target_departments
                if failed_only and effective_target_departments is None:
                    effective_target_departments = await asyncio.to_thread(
                        self.repository.get_failed_department_codes, target_term
                    )
                    if not effective_target_departments:
                        logger.info(
                            "Scrape %s: term %s has 0 failed departments to scrape",
                            run_id, target_term,
                        )
                        completed_at = datetime.now(timezone.utc).isoformat()
                        summary.status = RunStatus.COMPLETED
                        summary.completed_at = completed_at
                        summary.total_courses = 0
                        summary.total_slots = 0
                        summary.changes_detected = 0
                        summary.total_departments = 0
                        summary.completed_departments = 0
                        await asyncio.to_thread(self.repository.save_scrape_run, summary)
                        self._current_progress = None
                        self._last_run_summary = summary
                        self._last_run_time = datetime.now(timezone.utc)
                        self._run_count += 1
                        return summary

                # 2. Scrape & compute change deltas
                result, deltas = await self._scrape_and_compute_deltas(
                    target_term=target_term,
                    target_departments=effective_target_departments,
                    skip_already_scraped=skip_already_scraped,
                    run_id=run_id,
                    crawl_catalog=crawl_catalog,
                    prefetched_viewstate=prefetched_vs,
                    respect_freshness_ttl=respect_freshness_ttl,
                )
                logger.info(
                    "Scrape %s: finished scraping %d courses, %d changes detected",
                    run_id, len(result.courses), len(deltas),
                )

                # 3. Atomic off-event-loop persistence
                await self._persist_cycle_data(
                    target_term,
                    result,
                    deltas,
                    run_id,
                    is_full_discovery=(
                        effective_target_departments is None and not skip_already_scraped
                    ),
                )
                logger.info("Scrape %s: persisted courses and deltas", run_id)

                # 4. Optional quota snapshot capture
                if capture_quota:
                    await self._capture_live_quotas_safe(target_term, result.courses, run_id)

                # 5. Finalize run metrics using explicit transition authority
                total_slots = sum(len(c.slots) for c in result.courses)
                completed_at = datetime.now(timezone.utc).isoformat()

                summary.total_departments = len(result.succeeded_departments) + len(result.failed_departments)
                summary.completed_departments = len(result.succeeded_departments)
                summary.status = compute_run_status(
                    summary.total_departments, summary.completed_departments
                )
                summary.completed_at = completed_at
                summary.total_courses = len(result.courses)
                summary.total_slots = total_slots
                summary.changes_detected = len(deltas)
                await asyncio.to_thread(self.repository.save_scrape_run, summary)

                # 6. Artifact exports & webhook dispatch
                await self._dispatch_artifacts_and_webhooks(
                    target_term=target_term,
                    summary=summary,
                    courses=result.courses,
                    deltas=deltas,
                    export=export,
                    dispatch_webhooks=dispatch_webhooks,
                    run_id=run_id,
                    has_enrichment_updates=bool(result.updated_syllabi or result.catalog_descriptions),
                )

                # 7. Periodic stale data pruning
                await self._prune_stale_data_safe(run_id)

                logger.info(
                    "Scrape %s: completed (%s) — %d courses, %d slots, %d changes",
                    run_id, summary.status.value, len(result.courses), total_slots, len(deltas),
                )
                self._current_progress = None
                self._last_run_summary = summary
                self._last_run_time = datetime.now(timezone.utc)
                self._run_count += 1
                return summary

            except asyncio.CancelledError:
                summary.status = RunStatus.CANCELLED
                summary.completed_at = datetime.now(timezone.utc).isoformat()
                summary.error_message = "Scrape cycle was cancelled"
                await self._save_terminal_run_safe(summary, run_id, "cancelled")
                self._last_run_summary = summary
                self._last_run_time = datetime.now(timezone.utc)
                raise

            except Exception as exc:
                logger.exception("Scrape %s: failed with error: %s", run_id, exc)
                summary.status = RunStatus.FAILED
                summary.completed_at = datetime.now(timezone.utc).isoformat()
                summary.error_message = str(exc)
                await self._save_terminal_run_safe(summary, run_id, "failed")
                self._last_run_summary = summary
                self._last_run_time = datetime.now(timezone.utc)
                raise
            finally:
                self._current_progress = None
                self._cycle_state = SchedulerCycleState.IDLE

    async def _resolve_all_terms_list(self) -> list[str]:
        """Discover portal terms or fall back to cached DB terms."""
        try:
            terms = await discover_terms(self.client)
        except Exception as exc:
            logger.warning(
                "discover_terms failed in all-terms cycle: %s. Falling back to cached terms.",
                exc,
            )
            terms = []
        if terms:
            return terms
        terms = await asyncio.to_thread(self.repository.get_terms)
        if not terms:
            raise ScrapeSchedulerError(
                "No academic terms discovered from portal or cached in database."
            )
        logger.info("Using %d cached terms for all-terms cycle: %s", len(terms), terms)
        return terms

    async def execute_all_terms_cycle(
        self,
        export: bool = True,
        dispatch_webhooks: bool = True,
        capture_quota: bool = False,
        target_departments: list[str] | None = None,
        skip_already_scraped: bool = False,
        failed_only: bool = False,
    ) -> list[ScrapeRunSummary]:
        """Discover every term the portal currently exposes and scrape each one sequentially.

        Each term is scraped as its own independent run (own run_id, own delta
        computation, own persistence) via execute_scrape_cycle. A failure on one
        term is logged and does not abort the remaining terms -- the returned
        list only contains summaries for terms that completed (successfully or
        not); a term whose exception propagated past execute_scrape_cycle is
        skipped from the returned list but is still recorded in the scrape_runs
        table with status FAILED by execute_scrape_cycle itself.
        """
        if (
            self._all_terms_lock.locked()
            or self._cycle_lock.locked()
            or self._cycle_state == SchedulerCycleState.SCRAPING
        ):
            raise ScrapeAlreadyRunningError("A scrape cycle is already in progress.")

        async with self._all_terms_lock:
            scope_token = _ALL_TERMS_CYCLE_SCOPE.set(True)
            try:
                terms = await self._resolve_all_terms_list()
                logger.info(
                    "Starting all-terms scrape cycle: %d terms discovered: %s (failed_only=%s, skip_already_scraped=%s)",
                    len(terms), terms, failed_only, skip_already_scraped,
                )
                summaries: list[ScrapeRunSummary] = []
                catalog_crawled = False
                for t in terms:
                    try:
                        effective_depts = target_departments
                        if failed_only:
                            effective_depts = await asyncio.to_thread(
                                self.repository.get_failed_department_codes, t
                            )
                            if not effective_depts:
                                logger.info(
                                    "All-terms cycle (failed only): term %s has no failed departments, skipping", t
                                )
                                continue
                        summary = await self.execute_scrape_cycle(
                            term=t,
                            export=export,
                            dispatch_webhooks=dispatch_webhooks,
                            capture_quota=capture_quota,
                            target_departments=effective_depts,
                            skip_already_scraped=False if failed_only else skip_already_scraped,
                            failed_only=failed_only,
                            crawl_catalog=not catalog_crawled,
                        )
                        catalog_crawled = True
                        summaries.append(summary)
                    except Exception:
                        logger.exception(
                            "All-terms cycle: term %s failed, continuing with remaining terms", t
                        )

                logger.info(
                    "All-terms scrape cycle complete: %d/%d terms succeeded",
                    len(summaries),
                    len(terms),
                )
                return summaries
            finally:
                _ALL_TERMS_CYCLE_SCOPE.reset(scope_token)

    def _compute_next_delay(self) -> float:
        """Compute sleep seconds until the next execution timestamp."""
        now = datetime.now(timezone.utc)
        if self.cron_expression:
            cron = croniter.croniter(self.cron_expression, now)
            next_dt = cron.get_next(datetime)
            self._next_run_time = next_dt
            delay = (next_dt - now).total_seconds()
            return max(0.0, delay)

        interval = max(0.0, float(self.interval_seconds))
        if self._last_run_time is not None:
            elapsed = (now - self._last_run_time).total_seconds()
            delay = min(interval, max(0.0, interval - elapsed))
        else:
            delay = interval

        self._next_run_time = now + timedelta(seconds=delay)
        return delay

    def _safe_compute_delay(self) -> float:
        """Compute next schedule delay with safe fallback on unexpected errors."""
        try:
            return self._compute_next_delay()
        except Exception:
            logger.exception("Failed to compute next schedule delay, falling back to %ds", self.interval_seconds)
            return max(0.0, float(self.interval_seconds))

    async def _refresh_persisted_run(self) -> bool:
        """Refresh persisted latest run off the event loop; return True if advanced."""
        if self.cron_expression:
            return False
        try:
            latest = await asyncio.to_thread(self.repository.get_latest_run)
            return self._apply_persisted_run(latest)
        except Exception:
            logger.debug("Could not refresh persisted latest run before delay calculation", exc_info=True)
            return False

    async def _sleep_until_wake(self, timeout: float) -> bool:
        """Wait for wake event or timeout; return True if woken, False on timeout."""
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def _schedule_loop(self) -> None:
        """Continuous background execution loop."""
        try:
            while self._daemon_state == SchedulerDaemonState.RUNNING:
                self._wake_event.clear()
                delay = self._safe_compute_delay()
                if await self._refresh_persisted_run():
                    delay = self._safe_compute_delay()

                if await self._sleep_until_wake(delay):
                    continue
                if self._daemon_state != SchedulerDaemonState.RUNNING:
                    break

                if self.is_scraping:
                    logger.info("Scheduled scrape cycle skipped: another cycle is already active")
                    await self._sleep_until_wake(min(30.0, max(1.0, float(self.interval_seconds))))
                    continue

                try:
                    await self.execute_scrape_cycle(
                        capture_quota=self.settings.scraper_capture_quota,
                        respect_freshness_ttl=True,
                    )
                except ScrapeAlreadyRunningError:
                    logger.info("Scheduled scrape cycle skipped: another cycle is already active")
                    # Back off briefly so an overdue tick colliding with a manual run cannot spin-loop
                    await self._sleep_until_wake(min(30.0, max(1.0, float(self.interval_seconds))))
                except Exception:
                    logger.exception("Scheduled scrape cycle failed")
        except asyncio.CancelledError:
            return

    def trigger_background_cycle(self, coro_factory: Any) -> asyncio.Task[Any]:
        """Atomically reserve the cycle slot synchronously before spawning a background task."""
        if self.is_scraping:
            raise ScrapeAlreadyRunningError("A scrape cycle is already in progress.")
        self._pending_launch = True

        async def _guarded() -> Any:
            try:
                return await coro_factory()
            finally:
                self._pending_launch = False

        try:
            return self.run_in_background(_guarded())
        except BaseException:
            self._pending_launch = False
            raise

    def run_in_background(self, coro: Any) -> asyncio.Task[Any]:
        """Schedule a coroutine as a background task, retaining a strong reference."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)

        def _on_done(t: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logger.error("Background scrape task failed", exc_info=t.exception())

        task.add_done_callback(_on_done)
        return task

    def start(self) -> asyncio.Task[None]:
        """Start the background periodic scheduling daemon."""
        if self.is_running and self._task is not None:
            return self._task

        self._wake_event.clear()
        self._daemon_state = SchedulerDaemonState.RUNNING
        self._task = asyncio.create_task(self._schedule_loop())
        return self._task

    async def stop(self) -> None:
        """Gracefully stop the background scheduling daemon and clear transient schedule state."""
        self._daemon_state = SchedulerDaemonState.STOPPING
        self._wake_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        if self._background_tasks:
            tasks = list(self._background_tasks)
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._background_tasks.clear()

        self._next_run_time = None
        self._current_progress = None
        self._pending_launch = False
        self._daemon_state = SchedulerDaemonState.STOPPED

    async def aclose(self) -> None:
        """Clean up background tasks and internal scraper client."""
        await self.stop()
        if self._background_tasks:
            tasks = list(self._background_tasks)
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._background_tasks.clear()
        if self._owns_client:
            await self.client.aclose()
        if self.webhook_dispatcher is not None:
            await self.webhook_dispatcher.aclose()
