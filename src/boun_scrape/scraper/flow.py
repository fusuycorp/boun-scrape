"""Asynchronous scraping workflows for Boğaziçi course schedules."""

import asyncio
import inspect
import logging
from collections.abc import Callable
from typing import Any

from boun_scrape.domain.models import Course, Department, TermScrapeResult
from boun_scrape.scraper.client import (
    BounHttpError,
    BounScraperClient,
    RecaptchaBlockedError,
    SessionExpiredError,
)
from boun_scrape.scraper.parser import (
    extract_viewstate_and_semesters,
    parse_departments_from_html,
    parse_schedules_from_html,
)

logger = logging.getLogger(__name__)

SCHEDULE_SEMESTER_URL = "/buis/General/schedule.aspx?p=semester"
SCHEDULE_DEPT_URL = "/scripts/sch.asp"


DEFAULT_KNOWN_DEPARTMENT_CODES: list[tuple[str, str]] = [
    ("AD", "ADMINISTRATION"),
    ("AE", "ADULT EDUCATION"),
    ("ASIA", "ASIAN STUDIES"),
    ("ATA", "ATATURK INSTITUTE FOR MODERN TURKISH HISTORY"),
    ("AUTO", "AUTOMOTIVE ENGINEERING"),
    ("BIS", "BUSINESS INFORMATION SYSTEMS"),
    ("BM", "BIOMEDICAL ENGINEERING"),
    ("BME", "BIOMEDICAL ENGINEERING"),
    ("BPH", "BIOPHYSICS"),
    ("BUS", "MANAGEMENT"),
    ("CET", "COMPUTER EDUCATION & EDUCATIONAL TECHNOLOGY"),
    ("CHE", "CHEMICAL ENGINEERING"),
    ("CHEM", "CHEMISTRY"),
    ("CHIN", "CHINESE"),
    ("CINT", "CONFERENCE INTERPRETING"),
    ("CL", "CLASSICAL LANGUAGES"),
    ("CMPE", "COMPUTER ENGINEERING"),
    ("COGS", "COGNITIVE SCIENCE"),
    ("CONF", "CONFERENCE INTERPRETING"),
    ("CS", "COMPUTER SCIENCE"),
    ("CTR", "CONSTRUCTION TECHNOLOGY AND MANAGEMENT"),
    ("DR", "DIRECTING"),
    ("EC", "ECONOMICS"),
    ("ECE", "EARLY CHILDHOOD EDUCATION"),
    ("ED", "EDUCATIONAL SCIENCES"),
    ("EE", "ELECTRICAL & ELECTRONICS ENGINEERING"),
    ("EF", "FACULTY OF EDUCATION"),
    ("EFL", "ENGLISH AS A FOREIGN LANGUAGE"),
    ("ENG", "ENGLISH"),
    ("ENGC", "ENGLISH COMPOSITION"),
    ("ENGR", "ENGINEERING"),
    ("ENV", "ENVIRONMENTAL SCIENCES"),
    ("ENVT", "ENVIRONMENTAL TECHNOLOGY"),
    ("EQE", "EARTHQUAKE ENGINEERING"),
    ("ERM", "EXECUTIVE REAL ESTATE MANAGEMENT"),
    ("ESC", "ENVIRONMENTAL SCIENCES"),
    ("ETM", "ENGINEERING AND TECHNOLOGY MANAGEMENT"),
    ("EX", "EXCHANGE"),
    ("FA", "FINE ARTS"),
    ("FLED", "FOREIGN LANGUAGE EDUCATION"),
    ("FPA", "FILM AND PERFORMING ARTS"),
    ("FRE", "FRENCH"),
    ("GE", "GENERAL EDUCATION"),
    ("GED", "GENERAL EDUCATION"),
    ("GER", "GERMAN"),
    ("GPH", "GEOPHYSICS"),
    ("GUID", "GUIDANCE & PSYCHOLOGICAL COUNSELING"),
    ("HIST", "HISTORY"),
    ("HUM", "HUMANITIES"),
    ("IE", "INDUSTRIAL ENGINEERING"),
    ("INTR", "INTERNATIONAL RELATIONS"),
    ("INTT", "INTERNATIONAL TRADE"),
    ("ITA", "ITALIAN"),
    ("JP", "JAPANESE"),
    ("KOR", "KOREAN"),
    ("LAT", "LATIN"),
    ("LAW", "LAW"),
    ("LING", "LINGUISTICS"),
    ("LL", "LIFELONG LEARNING"),
    ("LS", "LEARNING SCIENCES"),
    ("MATH", "MATHEMATICS"),
    ("ME", "MECHANICAL ENGINEERING"),
    ("MED", "MEDICAL EDUCATION"),
    ("MECA", "MECHATRONICS"),
    ("MIR", "INTERNATIONAL RELATIONS: TURKEY, EUROPE AND THE MIDDLE EAST"),
    ("MIS", "MANAGEMENT INFORMATION SYSTEMS"),
    ("MS", "MATERIALS SCIENCE"),
    ("PA", "PERFORMING ARTS"),
    ("PE", "PHYSICAL EDUCATION"),
    ("PHIL", "PHILOSOPHY"),
    ("PHYS", "PHYSICS"),
    ("POLS", "POLITICAL SCIENCE & INTERNATIONAL RELATIONS"),
    ("PRED", "PRIMARY EDUCATION"),
    ("PSY", "PSYCHOLOGY"),
    ("RU", "RUSSIAN"),
    ("SCED", "SECONDARY SCHOOL SCIENCE AND MATHEMATICS EDUCATION"),
    ("SCO", "SYSTEMS AND CONTROL"),
    ("SE", "SOFTWARE ENGINEERING"),
    ("SOC", "SOCIOLOGY"),
    ("SPAN", "SPANISH"),
    ("SPL", "SPECIAL EDUCATION"),
    ("STS", "SCIENCE, TECHNOLOGY AND SOCIETY"),
    ("SWE", "SOFTWARE ENGINEERING"),
    ("SWO", "SOCIAL WORK"),
    ("TK", "TURKISH"),
    ("TRM", "TOURISM MANAGEMENT"),
    ("TRP", "TRANSLATION STUDIES"),
    ("TRX", "TRANSLATION AND INTERPRETING"),
    ("TS", "TURKISH STUDIES"),
    ("TURK", "TURKISH LANGUAGE & LITERATURE"),
    ("WTR", "WRITING"),
    ("WW", "WESTERN LANGUAGES"),
    ("XMBA", "EXECUTIVE MBA"),
    ("YADYOK", "SCHOOL OF FOREIGN LANGUAGES"),
]


async def fetch_semester_page(client: BounScraperClient) -> tuple[dict[str, str], list[str]]:
    """Fetch schedule semester page once and extract both ASP.NET ViewState and term list."""
    response = await client.get(SCHEDULE_SEMESTER_URL)
    return extract_viewstate_and_semesters(response.text)


async def discover_terms(client: BounScraperClient) -> list[str]:
    """Discover available academic terms from the schedule semester page."""
    _, terms = await fetch_semester_page(client)
    return terms


async def check_portal_canary(client: BounScraperClient) -> bool:
    """Probe the portal root endpoint with strict timeout to determine if registration is hard down."""
    try:
        response = await client.get(SCHEDULE_SEMESTER_URL, retries=1)
        return response.status_code == 200 and len(response.text) > 100
    except Exception:
        return False


async def fetch_departments(
    client: BounScraperClient,
    term: str,
    *,
    prefetched_viewstate: dict[str, str] | None = None,
) -> list[Department]:
    """Fetch the list of departments offering courses in a given term."""
    # Step 1: Reuse ViewState from discover_terms when available, avoiding a duplicate GET
    if prefetched_viewstate and prefetched_viewstate.get("__VIEWSTATE"):
        vs_dict = prefetched_viewstate
    else:
        init_resp = await client.get(SCHEDULE_SEMESTER_URL)
        vs_dict, _ = extract_viewstate_and_semesters(init_resp.text)

    token = client.recaptcha_token

    # Step 2: Submit search form for target semester
    post_data = {
        "__VIEWSTATE": vs_dict.get("__VIEWSTATE", ""),
        "__VIEWSTATEGENERATOR": vs_dict.get("__VIEWSTATEGENERATOR", ""),
        "__EVENTVALIDATION": vs_dict.get("__EVENTVALIDATION", ""),
        "ctl00$cphMainContent$ddlSemester": term,
        "ctl00$cphMainContent$btnSearch": "Go",
        "ctl00$cphMainContent$gRecResp": token,
    }

    try:
        resp = await client.post(SCHEDULE_SEMESTER_URL, data=post_data)
    finally:
        if token:
            client.invalidate_recaptcha_token()

    departments = parse_departments_from_html(resp.text)

    if not departments:
        logger.warning("fetch_departments: no departments found in response for term %s", term)

    return departments


async def fetch_department_schedule(
    client: BounScraperClient, term: str, dept: Department | str
) -> list[Course]:
    """Fetch and parse all courses and slots for a single department in a term."""
    if isinstance(dept, Department):
        dept_code = dept.code
        bolum = dept.bolum or dept.name
    else:
        dept_code = str(dept)
        bolum = ""

    params = {
        "donem": term,
        "kisaadi": dept_code,
        "bolum": bolum,
    }

    try:
        response = await client.get(SCHEDULE_DEPT_URL, params=params)
    except BounHttpError as exc:
        if exc.status_code == 500 and bolum:
            logger.info(
                "Portal returned 500 for department %s with bolum='%s'; retrying with empty bolum fallback",
                dept_code,
                bolum,
            )
            fallback_params = {
                "donem": term,
                "kisaadi": dept_code,
                "bolum": "",
            }
            response = await client.get(SCHEDULE_DEPT_URL, params=fallback_params)
        else:
            raise

    return parse_schedules_from_html(
        response.text,
        term=term,
        department_code=dept_code,
    )


async def _resolve_pipeline_departments(
    client: BounScraperClient,
    term: str,
    cached_departments: list[Department] | None,
    target_departments: list[str] | None,
    skip_already_scraped: bool,
    completed_department_codes: set[str] | None,
    *,
    prefetched_viewstate: dict[str, str] | None = None,
    historical_departments: list[Department] | None = None,
) -> list[Department]:
    """Fetch and filter the list of target departments for scrape_term_pipeline."""
    departments: list[Department] = []
    fetch_error: Exception | None = None
    try:
        departments = await fetch_departments(client, term, prefetched_viewstate=prefetched_viewstate)
    except Exception as exc:
        fetch_error = exc
        logger.warning(
            "fetch_departments failed for term %s: %s. Attempting fallback to cached/historical/heuristic departments.",
            term,
            exc,
        )

    if not departments:
        if cached_departments:
            logger.info(
                "Using %d cached departments for term %s (live discovery blocked/unavailable)",
                len(cached_departments),
                term,
            )
            departments = cached_departments
        elif historical_departments:
            logger.info(
                "Using %d historically known DB departments for term %s (live discovery blocked/unavailable)",
                len(historical_departments),
                term,
            )
            departments = historical_departments
        else:
            logger.warning(
                "No cached/historical departments found for term %s and live discovery failed (%s). "
                "Dropping into heuristic mode using %d default known Boğaziçi departments.",
                term,
                fetch_error or "no departments returned",
                len(DEFAULT_KNOWN_DEPARTMENT_CODES),
            )
            departments = [
                Department(code=code, name=name, bolum=name)
                for code, name in DEFAULT_KNOWN_DEPARTMENT_CODES
            ]

    if target_departments:
        target_set = {d.upper().strip() for d in target_departments}
        departments = [d for d in departments if d.code.upper() in target_set]

    if skip_already_scraped and completed_department_codes:
        skipped_count = sum(1 for d in departments if d.code in completed_department_codes)
        if skipped_count > 0:
            logger.info(
                "Skipping %d already-scraped departments for term %s (incremental mode)",
                skipped_count,
                term,
            )
            departments = [d for d in departments if d.code not in completed_department_codes]

    return departments


def _partition_dept_results(
    departments: list[Department],
    results: list[list[Course] | BaseException],
) -> tuple[list[Course], list[tuple[Department, BaseException]], list[str], list[str]]:
    """Separate succeeded department courses from failures."""
    all_courses: list[Course] = []
    failures: list[tuple[Department, BaseException]] = []
    succeeded: list[str] = []
    failed: list[str] = []
    for dept, result in zip(departments, results):
        if isinstance(result, BaseException):
            failures.append((dept, result))
            failed.append(dept.code)
            continue
        all_courses.extend(result)
        succeeded.append(dept.code)
    return all_courses, failures, succeeded, failed


class _TermScrapeExecutor:
    """State holder for a concurrent term crawl with non-blocking canary circuit breaking."""

    def __init__(
        self,
        client: BounScraperClient,
        term: str,
        total_depts: int,
        concurrency: int,
        progress_callback: Callable[[int, int, Department, list[Course]], Any] | None,
    ) -> None:
        self.client = client
        self.term = term
        self.total_depts = total_depts
        self.progress_callback = progress_callback
        self.completed_count = 0
        self.lock = asyncio.Lock()
        self.sem = asyncio.Semaphore(concurrency)
        self.consecutive_failures = 0
        self.circuit_breaker_tripped = False
        self.canary_in_flight = False
        self.failure_lock = asyncio.Lock()

    async def handle_failure_with_canary(self) -> None:
        """Track consecutive department failures and run root canary outside the lock."""
        should_probe = False
        async with self.failure_lock:
            self.consecutive_failures += 1
            if (
                self.consecutive_failures >= 2
                and not self.circuit_breaker_tripped
                and not self.canary_in_flight
            ):
                self.canary_in_flight = True
                should_probe = True
                logger.warning(
                    "Encountered %d consecutive department failures for term %s; checking portal root canary...",
                    self.consecutive_failures,
                    self.term,
                )
        if not should_probe:
            return
        try:
            canary_ok = await check_portal_canary(self.client)
        finally:
            async with self.failure_lock:
                self.canary_in_flight = False
        if not canary_ok:
            async with self.failure_lock:
                self.circuit_breaker_tripped = True
            logger.error(
                "Portal root canary probe failed! Tripping circuit breaker — registration portal is HARD DOWN."
            )

    async def scrape_single_dept(self, dept: Department) -> list[Course]:
        """Scrape a single department under semaphore concurrency and circuit breaker guard."""
        if self.circuit_breaker_tripped:
            raise BounHttpError("Circuit breaker active: registration portal is hard down")

        async with self.sem:
            if self.circuit_breaker_tripped:
                raise BounHttpError("Circuit breaker active: registration portal is hard down")
            try:
                courses = await fetch_department_schedule(self.client, self.term, dept)
                async with self.failure_lock:
                    self.consecutive_failures = 0
            except (asyncio.CancelledError, RecaptchaBlockedError, SessionExpiredError):
                raise
            except Exception:
                await self.handle_failure_with_canary()
                raise

            async with self.lock:
                self.completed_count += 1
                current_completed = self.completed_count

            if self.progress_callback is not None:
                cb_res = self.progress_callback(current_completed, self.total_depts, dept, courses)
                if inspect.isawaitable(cb_res):
                    await cb_res
            return courses


async def _run_secondary_retry_sweep(
    executor: _TermScrapeExecutor,
    term: str,
    failures: list[tuple[Department, BaseException]],
    all_courses: list[Course],
    succeeded_departments: list[str],
    failed_departments: list[str],
) -> tuple[list[tuple[Department, BaseException]], list[str]]:
    """Retry transiently failed departments once after a brief backoff."""
    retry_candidates = [dept for dept, _ in failures]
    logger.info(
        "Performing secondary retry sweep for %d failed departments in term %s...",
        len(retry_candidates),
        term,
    )
    await asyncio.sleep(1.0)
    retry_results = await asyncio.gather(
        *[executor.scrape_single_dept(d) for d in retry_candidates],
        return_exceptions=True,
    )
    recovered_depts: set[str] = set()
    remaining_failures: list[tuple[Department, BaseException]] = []
    for dept, res in zip(retry_candidates, retry_results):
        if not isinstance(res, BaseException):
            all_courses.extend(res)
            succeeded_departments.append(dept.code)
            recovered_depts.add(dept.code)
            logger.info("Department %s recovered on secondary retry sweep", dept.code)
        else:
            remaining_failures.append((dept, res))
    if not recovered_depts:
        return remaining_failures, failed_departments
    return (
        remaining_failures,
        [code for code in failed_departments if code not in recovered_depts],
    )


def _raise_fatal_failure(failures: list[tuple[Department, BaseException]]) -> None:
    """Propagate cancellation or session/captcha auth errors instead of swallowing them."""
    for _, exc in failures:
        if isinstance(exc, (asyncio.CancelledError, RecaptchaBlockedError, SessionExpiredError)):
            raise exc


async def scrape_term_pipeline(
    client: BounScraperClient,
    term: str,
    progress_callback: (
        Callable[[int, int, Department, list[Course]], Any] | None
    ) = None,
    concurrency: int = 10,
    cached_departments: list[Department] | None = None,
    target_departments: list[str] | None = None,
    skip_already_scraped: bool = False,
    completed_department_codes: set[str] | None = None,
    prefetched_viewstate: dict[str, str] | None = None,
    historical_departments: list[Department] | None = None,
) -> TermScrapeResult:
    """Execute end-to-end term scraping pipeline with concurrency rate-limiting."""
    departments = await _resolve_pipeline_departments(
        client,
        term,
        cached_departments,
        target_departments,
        skip_already_scraped,
        completed_department_codes,
        prefetched_viewstate=prefetched_viewstate,
        historical_departments=historical_departments,
    )
    if not departments:
        logger.info("No departments remaining to scrape for term %s after filters", term)
        return TermScrapeResult(
            courses=[], departments=[], succeeded_departments=[], failed_departments=[]
        )

    executor = _TermScrapeExecutor(client, term, len(departments), concurrency, progress_callback)
    results = await asyncio.gather(
        *[executor.scrape_single_dept(d) for d in departments], return_exceptions=True
    )

    all_courses, failures, succeeded_departments, failed_departments = _partition_dept_results(
        departments, list(results)
    )
    _raise_fatal_failure(failures)
    if executor.circuit_breaker_tripped:
        raise BounHttpError("Registration portal is hard down (circuit breaker tripped via failed root canary)")

    if failures:
        failures, failed_departments = await _run_secondary_retry_sweep(
            executor, term, failures, all_courses, succeeded_departments, failed_departments
        )
        _raise_fatal_failure(failures)
        if executor.circuit_breaker_tripped:
            raise BounHttpError("Registration portal is hard down (circuit breaker tripped via failed root canary)")

    if failures:
        logger.warning(
            "%d/%d departments failed to scrape for term %s: %s",
            len(failures),
            len(departments),
            term,
            ", ".join(f"{dept.code}: {exc}" for dept, exc in failures),
        )
        if len(failures) == len(departments):
            raise failures[0][1]

    return TermScrapeResult(
        courses=all_courses,
        departments=departments,
        succeeded_departments=succeeded_departments,
        failed_departments=failed_departments,
    )
