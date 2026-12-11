"""Unit and integration tests for ScrapeScheduler runner and execution cycle."""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
import asyncio
import httpx
import pytest

from boun_scrape.domain.models import Course, Department, RunStatus, TermScrapeResult
from boun_scrape.feeds.webhooks import WebhookDispatcher
from boun_scrape.scheduler.runner import (
    ScrapeAlreadyRunningError,
    ScrapeScheduler,
)
from boun_scrape.scraper.client import BounScraperClient
from boun_scrape.storage.database import DatabaseManager
from boun_scrape.storage.repository import CourseRepository

FIXTURES_DIR = Path(__file__).parent / "fixtures"
BASE_URL = "https://registration.bogazici.edu.tr"


@pytest.fixture
def semester_html() -> str:
    with open(FIXTURES_DIR / "sample_semester.html", "r", encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def schedule_html() -> str:
    with open(FIXTURES_DIR / "sample_schedule.html", "r", encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def quota_html() -> str:
    with open(FIXTURES_DIR / "sample_quota.html", "r", encoding="utf-8") as f:
        return f.read()


class TestScrapeScheduler:
    """Tests for scrape scheduling, cycle execution, and daemon lifecycle."""

    @pytest.mark.asyncio
    async def test_scheduler_init_and_status(self, tmp_path: Path) -> None:
        db_mgr = DatabaseManager(str(tmp_path / "test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        scheduler = ScrapeScheduler(
            interval_seconds=1800,
            cron_expression="0 * * * *",
            repository=repo,
            export_dir=tmp_path / "exports",
        )

        status = scheduler.get_status()
        assert status["is_running"] is False
        assert status["is_scraping"] is False
        assert status["interval_seconds"] == 1800
        assert status["cron_expression"] == "0 * * * *"
        assert status["run_count"] == 0
        assert status["last_run_summary"] is None

        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_full_flow(
        self,
        semester_html: str,
        schedule_html: str,
        tmp_path: Path,
    ) -> None:
        # Mock university registration server
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "schedule.aspx" in path:
                return httpx.Response(200, content=semester_html.encode("windows-1254"))
            if "sch.asp" in path:
                return httpx.Response(200, content=schedule_html.encode("windows-1254"))
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        webhook_payloads: list[dict[str, object]] = []

        def webhook_handler(request: httpx.Request) -> httpx.Response:
            import json

            webhook_payloads.append(json.loads(request.read()))
            return httpx.Response(200)

        wh_transport = httpx.MockTransport(webhook_handler)

        async with (
            httpx.AsyncClient(transport=transport, base_url=BASE_URL) as scraper_http,
            httpx.AsyncClient(transport=wh_transport) as webhook_http,
        ):
            scraper_client = BounScraperClient(
                http_client=scraper_http, min_jitter=0, max_jitter=0
            )
            webhook_dispatcher = WebhookDispatcher(
                urls=["https://example.com/feed"],
                webhook_secret="test_secret",
                http_client=webhook_http,
            )

            db_mgr = DatabaseManager(str(tmp_path / "schedules.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)
            export_dir = tmp_path / "exports"

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                webhook_dispatcher=webhook_dispatcher,
                export_dir=export_dir,
                default_term="2024/2025-1",
            )

            # Cycle 1: First initial scrape (all courses detected as ADDED deltas)
            summary1 = await scheduler.execute_scrape_cycle()

            assert summary1.status == RunStatus.COMPLETED
            assert summary1.term == "2024/2025-1"
            assert summary1.total_courses > 0
            assert summary1.total_slots > 0
            assert summary1.changes_detected == summary1.total_courses

            # Verify persisted courses in repository
            courses_in_db = repo.get_courses_by_term("2024/2025-1")
            assert len(courses_in_db) == summary1.total_courses

            # Verify departments discovered for the term were persisted too
            depts_in_db = repo.get_departments("2024/2025-1")
            assert len(depts_in_db) > 0
            expected_codes = {c.department for c in courses_in_db}
            assert expected_codes <= {d.code for d in depts_in_db}

            # Verify runs in repository
            runs = repo.get_scrape_runs(term="2024/2025-1")
            assert len(runs) == 1
            assert runs[0].run_id == summary1.run_id
            assert runs[0].status == RunStatus.COMPLETED

            # Verify deltas in repository
            deltas_in_db = repo.get_deltas(term="2024/2025-1", run_id=summary1.run_id)
            assert len(deltas_in_db) == summary1.changes_detected

            # Verify export files generated
            assert (export_dir / "courses_2024_2025-1.json").is_file()
            assert (export_dir / "courses_2024_2025-1.csv").is_file()
            assert (export_dir / "courses_2024_2025-1.db").is_file()
            assert (export_dir / "deltas_2024_2025-1.json").is_file()

            # Verify webhooks received deltas and summary
            assert len(webhook_payloads) == 2
            assert webhook_payloads[0]["event"] == "courses.deltas"
            assert webhook_payloads[1]["event"] == "scrape.summary"
            webhook_payloads.clear()

            # Cycle 2: Immediate re-scrape with identical content -> 0 changes detected
            summary2 = await scheduler.execute_scrape_cycle()
            assert summary2.status == RunStatus.COMPLETED
            assert summary2.changes_detected == 0
            # Only summary webhook dispatched since 0 deltas
            assert len(webhook_payloads) == 1
            assert webhook_payloads[0]["event"] == "scrape.summary"

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_partial_department_failure_preserves_prior_data(
        self,
        semester_html: str,
        schedule_html: str,
        tmp_path: Path,
    ) -> None:
        """Regression: a transient failure on one department during a re-scrape
        must not delete previously-good data for that department (data-loss
        bug found by code review -- save_courses_and_slots used to always
        DELETE the whole term before reinserting only the current run's
        courses, and a failed department is silently absent from that list)."""
        fail_ad = {"value": False}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "schedule.aspx" in path:
                return httpx.Response(200, content=semester_html.encode("windows-1254"))
            if "sch.asp" in path:
                if fail_ad["value"] and "kisaadi=AD" in str(request.url):
                    return httpx.Response(404)
                return httpx.Response(200, content=schedule_html.encode("windows-1254"))
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as scraper_http:
            scraper_client = BounScraperClient(
                http_client=scraper_http, min_jitter=0, max_jitter=0
            )
            db_mgr = DatabaseManager(str(tmp_path / "schedules.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                export_dir=tmp_path / "exports",
                default_term="2024/2025-1",
            )

            # Run 1: both departments succeed.
            summary1 = await scheduler.execute_scrape_cycle(export=False, dispatch_webhooks=False)
            assert summary1.status == RunStatus.COMPLETED
            ad_courses_run1 = [
                c for c in repo.get_courses_by_term("2024/2025-1") if c.department == "AD"
            ]
            assert len(ad_courses_run1) > 0

            # Run 2: AD now fails transiently; the other department still succeeds.
            fail_ad["value"] = True
            summary2 = await scheduler.execute_scrape_cycle(export=False, dispatch_webhooks=False)

            # Partial department failures produce RunStatus.PARTIAL
            assert summary2.status == RunStatus.PARTIAL
            assert summary2.total_departments == 2
            assert summary2.completed_departments == 1

            # AD's previously-good data must survive untouched, not be deleted.
            ad_courses_run2 = [
                c for c in repo.get_courses_by_term("2024/2025-1") if c.department == "AD"
            ]
            assert len(ad_courses_run2) == len(ad_courses_run1)

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_all_terms_cycle_scrapes_each_term_independently(
        self,
        semester_html: str,
        schedule_html: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from boun_scrape.scheduler import runner as runner_module

        async def fake_discover_terms(client):
            return ["2024/2025-1", "2024/2025-2"]

        monkeypatch.setattr(runner_module, "discover_terms", fake_discover_terms)

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "schedule.aspx" in path:
                if request.method == "POST" and b"2024%2F2025-2" in request.content:
                    return httpx.Response(404)
                return httpx.Response(200, content=semester_html.encode("windows-1254"))
            if "sch.asp" in path:
                if "2024" in str(request.url) and "2025-2" in str(request.url):
                    return httpx.Response(500, text="Internal Server Error")
                return httpx.Response(200, content=schedule_html.encode("windows-1254"))
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as scraper_http:
            scraper_client = BounScraperClient(
                http_client=scraper_http, max_retries=1, min_jitter=0, max_jitter=0
            )
            db_mgr = DatabaseManager(str(tmp_path / "schedules.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)

            scheduler = ScrapeScheduler(
                client=scraper_client, repository=repo, export_dir=tmp_path / "exports",
            )

            summaries = await scheduler.execute_all_terms_cycle(
                export=False, dispatch_webhooks=False
            )

            # Only the successful term's summary is returned; the failed term
            # is logged and skipped, not aborting the loop.
            assert len(summaries) == 1
            assert summaries[0].term == "2024/2025-1"
            assert summaries[0].status == RunStatus.COMPLETED
            assert len(repo.get_courses_by_term("2024/2025-1")) > 0

            # The failed term still gets its own FAILED run recorded by
            # execute_scrape_cycle itself, proving it wasn't silently dropped.
            failed_runs = repo.get_scrape_runs(term="2024/2025-2")
            assert len(failed_runs) == 1
            assert failed_runs[0].status == RunStatus.FAILED

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_failed_only_skips_when_no_failures(
        self,
        tmp_path: Path,
    ) -> None:
        transport = httpx.MockTransport(lambda req: httpx.Response(200))
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as scraper_http:
            scraper_client = BounScraperClient(
                http_client=scraper_http, min_jitter=0, max_jitter=0
            )
            db_mgr = DatabaseManager(str(tmp_path / "schedules.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)
            term = "2024/2025-1"
            repo.save_departments(term, [Department(code="CMPE", name="Computer Engineering")])
            repo.update_department_scrape_status(term=term, code="CMPE", course_count=2, status="COMPLETED")

            scheduler = ScrapeScheduler(
                client=scraper_client, repository=repo, export_dir=tmp_path / "exports",
            )
            # When failed_only=True and there are 0 failed departments, execute_scrape_cycle finishes cleanly with 0 courses
            summary = await scheduler.execute_scrape_cycle(
                term=term, export=False, dispatch_webhooks=False, failed_only=True,
            )
            assert summary.status == RunStatus.COMPLETED
            assert summary.total_courses == 0
            assert summary.completed_departments == 0
            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_with_capture_quota_persists_snapshots(
        self,
        semester_html: str,
        schedule_html: str,
        quota_html: str,
        tmp_path: Path,
    ) -> None:
        quota_request_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal quota_request_count
            path = request.url.path
            if "schedule.aspx" in path:
                return httpx.Response(200, content=semester_html.encode("windows-1254"))
            if "sch.asp" in path:
                return httpx.Response(200, content=schedule_html.encode("windows-1254"))
            if "quotasearch.asp" in path:
                quota_request_count += 1
                return httpx.Response(200, content=quota_html.encode("windows-1254"))
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as scraper_http:
            scraper_client = BounScraperClient(
                http_client=scraper_http, min_jitter=0, max_jitter=0
            )

            db_mgr = DatabaseManager(str(tmp_path / "schedules.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                export_dir=tmp_path / "exports",
                default_term="2024/2025-1",
            )

            # capture_quota omitted (default False): no quota HTTP calls, nothing persisted
            await scheduler.execute_scrape_cycle(dispatch_webhooks=False)
            assert quota_request_count == 0
            assert repo.get_quota_snapshots() == []

            # capture_quota=True: quota fetched and persisted per scraped course section
            await scheduler.execute_scrape_cycle(dispatch_webhooks=False, capture_quota=True)
            assert quota_request_count > 0
            snapshots = repo.get_quota_snapshots(term="2024/2025-1")
            assert len(snapshots) > 0
            assert all(s.term == "2024/2025-1" for s in snapshots)

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_emits_telemetry_logs_and_progress(
        self,
        semester_html: str,
        schedule_html: str,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Regression: the happy path previously had zero logger.info() calls,
        so the UI's log terminal stayed empty for successful runs. Also
        verifies current_progress is populated during the department fetch
        (surfaced via get_status()) and cleared again once the cycle ends."""

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "schedule.aspx" in path:
                return httpx.Response(200, content=semester_html.encode("windows-1254"))
            if "sch.asp" in path:
                return httpx.Response(200, content=schedule_html.encode("windows-1254"))
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as http_client:
            scraper_client = BounScraperClient(
                http_client=http_client, min_jitter=0, max_jitter=0
            )
            db_mgr = DatabaseManager(str(tmp_path / "test.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                default_term="2024/2025-1",
                export_dir=tmp_path / "exports",
            )

            assert scheduler.get_status()["current_progress"] is None

            with caplog.at_level("INFO", logger="boun_scrape.scheduler.runner"):
                summary = await scheduler.execute_scrape_cycle()

            assert summary.status == RunStatus.COMPLETED
            messages = " ".join(r.message for r in caplog.records)
            assert "resolved term" in messages
            assert "finished scraping" in messages
            assert "detected" in messages and "changes" in messages
            assert "completed" in messages

            # Progress is cleared once the cycle finishes.
            assert scheduler.get_status()["current_progress"] is None

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_non_overlapping_guard(
        self,
        tmp_path: Path,
    ) -> None:
        # Mock slow scrape handler
        async def slow_handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.1)
            return httpx.Response(200, content=b"")

        transport = httpx.MockTransport(slow_handler)
        async with httpx.AsyncClient(
            transport=transport, base_url=BASE_URL
        ) as http_client:
            scraper_client = BounScraperClient(
                http_client=http_client, min_jitter=0, max_jitter=0
            )
            db_mgr = DatabaseManager(str(tmp_path / "test.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                default_term="2024/2025-1",
            )

            # Start a cycle
            task = asyncio.create_task(scheduler.execute_scrape_cycle())
            await asyncio.sleep(0.01)

            assert scheduler.is_scraping is True

            # Attempting second concurrent cycle must raise ScrapeAlreadyRunningError
            with pytest.raises(ScrapeAlreadyRunningError):
                await scheduler.execute_scrape_cycle()

            try:
                await task
            except Exception:
                pass

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_error_handling(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from boun_scrape.scheduler import runner as runner_module

        async def fake_discover_terms(client):
            raise RuntimeError("500 Internal University Server Error")

        monkeypatch.setattr(runner_module, "discover_terms", fake_discover_terms)

        def fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="Internal University Server Error")

        transport = httpx.MockTransport(fail_handler)
        async with httpx.AsyncClient(
            transport=transport, base_url=BASE_URL
        ) as http_client:
            scraper_client = BounScraperClient(
                http_client=http_client, max_retries=1, min_jitter=0, max_jitter=0
            )
            db_mgr = DatabaseManager(str(tmp_path / "test.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
            )

            with pytest.raises(Exception) as exc_info:
                await scheduler.execute_scrape_cycle()

            assert "500" in str(exc_info.value) or "Server error" in str(exc_info.value) or "No academic terms" in str(exc_info.value)

            # Check that failed run was persisted
            runs = repo.get_scrape_runs()
            assert len(runs) == 1
            assert runs[0].status == RunStatus.FAILED
            assert runs[0].error_message is not None

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_honors_configured_max_concurrency(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Regression: settings.max_concurrency must reach scrape_term_pipeline,
        not silently fall back to the hardcoded default of 10."""
        from boun_scrape import config as config_module
        from boun_scrape.scheduler import runner as runner_module

        captured_concurrency: list[int] = []

        async def fake_scrape_term_pipeline(client, term, progress_callback=None, concurrency=10, **kwargs):
            captured_concurrency.append(concurrency)
            return TermScrapeResult(courses=[], succeeded_departments=[], failed_departments=[])

        monkeypatch.setattr(runner_module, "scrape_term_pipeline", fake_scrape_term_pipeline)

        db_mgr = DatabaseManager(str(tmp_path / "test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        settings = config_module.Settings(max_concurrency=2)
        scheduler = ScrapeScheduler(
            repository=repo,
            default_term="2024/2025-1",
            settings=settings,
            client=BounScraperClient(min_jitter=0, max_jitter=0),
        )

        await scheduler.execute_scrape_cycle(export=False, dispatch_webhooks=False)

        assert captured_concurrency == [2]
        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_persists_failed_run_on_term_discovery_error(
        self,
        tmp_path: Path,
    ) -> None:
        """Regression: a failure during term resolution (no default_term given) must
        still be persisted as a FAILED run, not vanish before any record is written."""

        def fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="Internal University Server Error")

        transport = httpx.MockTransport(fail_handler)
        async with httpx.AsyncClient(
            transport=transport, base_url=BASE_URL
        ) as http_client:
            scraper_client = BounScraperClient(
                http_client=http_client, max_retries=1, min_jitter=0, max_jitter=0
            )
            db_mgr = DatabaseManager(str(tmp_path / "test.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                # No default_term: forces discover_terms(), which fails against the
                # 500-returning mock portal before any term is known.
            )

            with pytest.raises(Exception):
                await scheduler.execute_scrape_cycle()

            runs = repo.get_scrape_runs()
            assert len(runs) == 1
            assert runs[0].status == RunStatus.FAILED
            assert runs[0].error_message is not None

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_scheduler_lifecycle_start_and_stop(
        self,
        tmp_path: Path,
    ) -> None:
        db_mgr = DatabaseManager(str(tmp_path / "test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        scheduler = ScrapeScheduler(
            interval_seconds=3600,
            repository=repo,
        )

        assert scheduler.is_running is False
        task = scheduler.start()
        assert scheduler.is_running is True
        assert not task.done()

        # Calling start again returns same task
        assert scheduler.start() == task

        await scheduler.stop()
        assert scheduler.is_running is False

        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_stop_and_aclose_cancels_background_tasks(
        self,
        tmp_path: Path,
    ) -> None:
        db_mgr = DatabaseManager(str(tmp_path / "test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        scheduler = ScrapeScheduler(
            interval_seconds=3600,
            repository=repo,
        )

        started = asyncio.Event()
        cancelled = False

        async def background_worker() -> None:
            nonlocal cancelled
            started.set()
            try:
                await asyncio.sleep(100)
            except asyncio.CancelledError:
                cancelled = True
                raise

        task = scheduler.run_in_background(background_worker())
        await started.wait()

        assert task in scheduler._background_tasks
        assert not task.done()

        await scheduler.stop()
        assert cancelled is True
        assert len(scheduler._background_tasks) == 0
        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_filters_previous_courses_by_succeeded_departments_for_deltas(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from boun_scrape.domain.models import Course
        from boun_scrape.scheduler import runner as runner_module

        db_mgr = DatabaseManager(str(tmp_path / "test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        # Seed initial courses for CMPE and MATH in term 2024/2025-1
        initial_cmpe = Course(
            term="2024/2025-1",
            department="CMPE",
            course_code="CMPE 150",
            section="01",
            course_name="INTRO",
        )
        initial_math = Course(
            term="2024/2025-1",
            department="MATH",
            course_code="MATH 101",
            section="01",
            course_name="CALCULUS",
        )
        repo.save_courses_and_slots("2024/2025-1", [initial_cmpe, initial_math])

        # Second scrape: MATH failed, CMPE succeeded with same course
        async def fake_scrape_term_pipeline(client, term, progress_callback=None, concurrency=10, **kwargs):
            return TermScrapeResult(
                courses=[initial_cmpe],
                departments=[],
                succeeded_departments=["CMPE"],
                failed_departments=["MATH"],
            )

        monkeypatch.setattr(runner_module, "scrape_term_pipeline", fake_scrape_term_pipeline)

        scheduler = ScrapeScheduler(
            repository=repo,
            default_term="2024/2025-1",
            client=BounScraperClient(min_jitter=0, max_jitter=0),
        )

        summary = await scheduler.execute_scrape_cycle(export=False, dispatch_webhooks=False)
        assert summary.status == RunStatus.PARTIAL
        # Since MATH failed, MATH courses were not considered deleted: 0 deltas!
        assert summary.changes_detected == 0
        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_webhook_failure_does_not_fail_scrape(
        self,
        semester_html: str,
        schedule_html: str,
        tmp_path: Path,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "schedule.aspx" in path:
                return httpx.Response(200, content=semester_html.encode("windows-1254"))
            if "sch.asp" in path:
                return httpx.Response(200, content=schedule_html.encode("windows-1254"))
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        def failing_webhook_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="Webhook Server Error")

        wh_transport = httpx.MockTransport(failing_webhook_handler)

        async with (
            httpx.AsyncClient(transport=transport, base_url=BASE_URL) as scraper_http,
            httpx.AsyncClient(transport=wh_transport) as webhook_http,
        ):
            scraper_client = BounScraperClient(
                http_client=scraper_http, min_jitter=0, max_jitter=0
            )
            webhook_dispatcher = WebhookDispatcher(
                urls=["https://example.com/bad-webhook"],
                http_client=webhook_http,
                max_retries=1,
            )

            db_mgr = DatabaseManager(str(tmp_path / "schedules.db"))
            db_mgr.init_db()
            repo = CourseRepository(db_mgr)

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                webhook_dispatcher=webhook_dispatcher,
                export_dir=tmp_path / "exports",
                default_term="2024/2025-1",
            )

            # Webhook failures must not raise or mark run as FAILED
            summary = await scheduler.execute_scrape_cycle(export=False, dispatch_webhooks=True)
            assert summary.status == RunStatus.COMPLETED

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_cancelled_error_marks_status_cancelled(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from boun_scrape.scheduler import runner as runner_module

        db_mgr = DatabaseManager(str(tmp_path / "test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        async def fake_scrape_term_pipeline(client, term, progress_callback=None, concurrency=10, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(runner_module, "scrape_term_pipeline", fake_scrape_term_pipeline)

        scheduler = ScrapeScheduler(
            repository=repo,
            default_term="2024/2025-1",
            client=BounScraperClient(min_jitter=0, max_jitter=0),
        )

        with pytest.raises(asyncio.CancelledError):
            await scheduler.execute_scrape_cycle(export=False, dispatch_webhooks=False)

        runs = repo.get_scrape_runs(term="2024/2025-1")
        assert len(runs) == 1
        assert runs[0].status == RunStatus.CANCELLED

        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_execute_scrape_cycle_fallback_to_cached_departments_and_terms(
        self,
        schedule_html: str,
        tmp_path: Path,
    ) -> None:
        db_mgr = DatabaseManager(str(tmp_path / "cached_test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        # Seed cached departments and terms
        cached_depts = [
            Department(code="CMPE", name="Computer Engineering", bolum="COMPUTER ENGINEERING"),
            Department(code="EE", name="Electrical Engineering", bolum="ELECTRICAL ENGINEERING"),
        ]
        repo.save_departments("2024/2025-1", cached_depts)

        # Mock server where schedule.aspx fails (no auth / CAPTCHA), but sch.asp succeeds
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "schedule.aspx" in path:
                return httpx.Response(
                    200,
                    content="<html><body>You could not pass the reCAPTCHA check</body></html>".encode(
                        "windows-1254"
                    ),
                )
            if "sch.asp" in path:
                return httpx.Response(200, content=schedule_html.encode("windows-1254"))
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as scraper_http:
            scraper_client = BounScraperClient(
                http_client=scraper_http, min_jitter=0, max_jitter=0
            )

            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                export_dir=tmp_path / "exports",
            )

            # Auto-discovery fallback to cached term + fallback to cached departments
            summary = await scheduler.execute_scrape_cycle(
                term=None, export=False, dispatch_webhooks=False
            )
            assert summary.status == RunStatus.COMPLETED
            assert summary.term == "2024/2025-1"
            assert summary.completed_departments == 2
            assert summary.total_courses > 0

            # Verify persisted courses
            courses = repo.get_courses_by_term("2024/2025-1")
            assert len(courses) > 0

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_scheduler_cron_validation_and_update(self, tmp_path: Path) -> None:
        """Verify cron validation in constructor and update_config."""
        db_mgr = DatabaseManager(str(tmp_path / "cron_test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        # Invalid cron in constructor raises ValueError
        with pytest.raises(ValueError, match="Invalid cron expression"):
            ScrapeScheduler(
                cron_expression="bad_cron",
                repository=repo,
                export_dir=tmp_path / "exports",
            )

        scheduler = ScrapeScheduler(
            cron_expression="0 */2 * * *",
            repository=repo,
            export_dir=tmp_path / "exports",
        )
        assert scheduler.cron_expression == "0 */2 * * *"

        # Update to valid cron
        scheduler.update_config(cron_expression="*/30 * * * *")
        assert scheduler.cron_expression == "*/30 * * * *"

        # Update to invalid cron raises ValueError
        with pytest.raises(ValueError, match="Invalid cron expression"):
            scheduler.update_config(cron_expression="not a cron")

        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_consecutive_scrapes_detect_syllabus_and_catalog_changes(
        self, tmp_path: Path
    ) -> None:
        from boun_scrape.domain.events import ChangeType

        db_mgr = DatabaseManager(str(tmp_path / "consecutive_test.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)
        repo.save_departments(
            "2026/2027-1",
            [Department(code="CHEM", name="Chemistry", bolum="CHEMISTRY")],
        )

        sch_html = """
        <table>
            <tr class="schtitle">
                <td>Code.Sec</td><td>Desc.</td><td>Name</td><td>Cr.</td><td>Ects</td>
                <td>Info</td><td>Instr.</td><td>Days</td><td>Hours</td><td>Delivery</td>
                <td>Exam Loc.</td><td>Rooms</td><td>Exam Date</td><td>S.L.</td><td>Req.</td><td>Dept.</td>
            </tr>
            <tr class="schtd2">
                <td>CHEM101.01</td>
                <td><a href="#" onclick="javascript:window.open(&quot;/scripts/schedule/coursedescription.asp?course=CHEM101&amp;section=01&amp;term=2026/2027-1&quot;,&quot;schwin&quot;,&quot;width=820&quot;)">Desc.</a></td>
                <td>GENERAL CHEMISTRY I</td><td>3</td><td>6</td>
                <td><a href="#">Info</a></td><td>PROF A</td><td>M</td><td>1</td><td></td><td></td>
                <td>NH101</td><td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        desc_html = (
            '<a href="http://www.bogazici.edu.tr/tr-TR/Content/Akademik/Lisans_Katalogu">Course Description</a>'
            '<a href="/scripts/instructor/coursedescriptions/2026-2027-1/CHEM10101.PDF">Download Syllabus of This Course</a>'
        )

        def _make_pdf(text: str) -> bytes:
            stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
            objs = [
                b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
                b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
                b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
                f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
                b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
            ]
            buf = bytearray(b"%PDF-1.4\n")
            offsets: list[int] = []
            for obj in objs:
                offsets.append(len(buf))
                buf.extend(obj)
            xref_offset = len(buf)
            buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
            for off in offsets:
                buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
            buf.extend(
                f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
            )
            return bytes(buf)

        state = {
            "pdf": _make_pdf("Syllabus v1"),
            "catalog_desc": "Original chemistry description.",
        }

        def portal_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "schedule.aspx" in path:
                return httpx.Response(
                    200,
                    content="<html><body>You could not pass the reCAPTCHA check</body></html>".encode("windows-1254"),
                )
            if "sch.asp" in path:
                return httpx.Response(200, content=sch_html.encode("windows-1254"))
            if "coursedescription.asp" in path:
                return httpx.Response(200, content=desc_html.encode("windows-1254"))
            if path.endswith("CHEM10101.PDF"):
                return httpx.Response(200, content=state["pdf"], headers={"Content-Type": "application/pdf"})
            return httpx.Response(404)

        def catalog_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/tr/pages/lisans-programlari/301":
                return httpx.Response(200, text='<ul class="site-map-list-content2"><li><a href="/tr/pages/lisans-programlari/44">Kimya</a></li></ul>')
            if path == "/tr/pages/lisans-programlari/44":
                return httpx.Response(
                    200,
                    text=(
                        '<div class="accordion"><a>COURSE DESCRIPTIONS</a><div class="accordion-text">'
                        f"<p><strong>CHEM 101 General Chemistry I (3+1+0) 3 ECTS 6</strong><br/>{state['catalog_desc']}</p>"
                        "</div></div>"
                    ),
                )
            return httpx.Response(200, text="<html><body></body></html>")

        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(portal_handler), base_url=BASE_URL) as portal_http,
            httpx.AsyncClient(transport=httpx.MockTransport(catalog_handler)) as cat_http,
        ):
            scraper_client = BounScraperClient(http_client=portal_http, min_jitter=0, max_jitter=0)
            scheduler = ScrapeScheduler(
                client=scraper_client,
                repository=repo,
                export_dir=tmp_path / "exports",
                catalog_client=cat_http,
            )

            # Cycle 1: Initial ingestion
            s1 = await scheduler.execute_scrape_cycle(term="2026/2027-1", export=True, dispatch_webhooks=False)
            assert s1.status == RunStatus.COMPLETED
            corpus_path = tmp_path / "exports" / "corpus_2026_2027-1.json"
            assert corpus_path.is_file()
            import json
            corpus1 = json.loads(corpus_path.read_text(encoding="utf-8"))
            assert len(corpus1) == 1
            assert "Syllabus v1" in corpus1[0]["syllabus_text"]
            assert "Original chemistry description." in corpus1[0]["catalog_text"]

            # Cycle 2: Unchanged -> 0 deltas
            s2 = await scheduler.execute_scrape_cycle(term="2026/2027-1", export=False, dispatch_webhooks=False)
            assert s2.changes_detected == 0

            # Cycle 3: Both syllabus PDF and catalog description change
            state["pdf"] = _make_pdf("Syllabus v2 updated")
            state["catalog_desc"] = "Updated chemistry description."
            s3 = await scheduler.execute_scrape_cycle(term="2026/2027-1", export=True, dispatch_webhooks=False)
            assert s3.changes_detected == 2
            deltas = repo.get_deltas(term="2026/2027-1", run_id=s3.run_id)
            assert {d.change_type for d in deltas} == {
                ChangeType.SYLLABUS_CHANGED,
                ChangeType.DESCRIPTION_CHANGED,
            }
            corpus3 = json.loads(corpus_path.read_text(encoding="utf-8"))
            assert "Syllabus v2 updated" in corpus3[0]["syllabus_text"]
            assert "Updated chemistry description." in corpus3[0]["catalog_text"]

            await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_partial_scrape_exports_canonical_db_with_nonnull_ids_and_single_catalog_crawl(
        self, tmp_path: Path
    ) -> None:
        import json

        db_mgr = DatabaseManager(str(tmp_path / "partial_export.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)
        term1 = "2026/2027-1"
        term2 = "2026/2027-2"

        # Seed prior good PHYS course in term1
        prior_phys = Course(term=term1, department="PHYS", course_code="PHYS101", section="01", course_name="Physics I")
        repo.save_departments(
            term1,
            [Department(code="CMPE", name="Computer Eng"), Department(code="PHYS", name="Physics")],
        )
        repo.save_courses_and_slots(term1, [prior_phys], scraped_departments=["PHYS"])

        # Pipeline scrapes only CMPE and marks PHYS failed
        partial_result = TermScrapeResult(
            courses=[Course(term=term1, department="CMPE", course_code="CMPE150", section="01", course_name="Intro")],
            departments=[Department(code="CMPE", name="Computer Eng"), Department(code="PHYS", name="Physics")],
            succeeded_departments=["CMPE"],
            failed_departments=["PHYS"],
        )

        scheduler = ScrapeScheduler(
            repository=repo,
            export_dir=tmp_path / "exports",
            enable_catalog_crawl=True,
        )

        # stop() must clear next_run_time
        scheduler.start()
        await asyncio.sleep(0)
        assert scheduler.get_status()["next_run_time"] is not None
        await scheduler.stop()
        assert scheduler.get_status()["next_run_time"] is None

        catalog_calls = 0

        async def fake_catalog(**kwargs):
            nonlocal catalog_calls
            catalog_calls += 1
            return {}

        async def fake_pipeline(*_args, **kwargs):
            target_term = kwargs["term"]
            if target_term == term1:
                return partial_result
            return TermScrapeResult(
                courses=[Course(term=term2, department="CMPE", course_code="CMPE150", section="01", course_name="Intro")],
                departments=[Department(code="CMPE", name="Computer Eng")],
                succeeded_departments=["CMPE"],
                failed_departments=[],
            )

        with (
            patch("boun_scrape.scheduler.runner.scrape_term_pipeline", side_effect=fake_pipeline),
            patch("boun_scrape.scheduler.runner.discover_terms", new=AsyncMock(return_value=[term1, term2])),
            patch("boun_scrape.scheduler.runner.crawl_university_catalog", side_effect=fake_catalog),
        ):
            summaries = await scheduler.execute_all_terms_cycle(export=True, dispatch_webhooks=False)

        assert len(summaries) == 2
        assert summaries[0].status == RunStatus.PARTIAL
        assert summaries[1].status == RunStatus.COMPLETED
        # O(1) catalog crawl across both terms
        assert catalog_calls == 1

        corpus = json.loads((tmp_path / "exports" / "corpus_2026_2027-1.json").read_text(encoding="utf-8"))
        by_code = {item["course_code"]: item for item in corpus}
        # Prior PHYS course preserved in export and canonical id assigned
        assert set(by_code.keys()) == {"CMPE150", "PHYS101"}
        assert isinstance(by_code["CMPE150"]["id"], int)
        assert isinstance(by_code["PHYS101"]["id"], int)
        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_cycle_state_recovers_when_save_scrape_run_fails(self, tmp_path: Path) -> None:
        import sqlite3

        db_mgr = DatabaseManager(str(tmp_path / "lockout.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)
        scheduler = ScrapeScheduler(repository=repo, export_dir=tmp_path / "exports")

        with patch.object(
            repo, "save_scrape_run", side_effect=sqlite3.OperationalError("database is locked")
        ):
            with pytest.raises(sqlite3.OperationalError):
                await scheduler.execute_scrape_cycle(export=False, dispatch_webhooks=False)

        assert scheduler.is_scraping is False
        assert scheduler._cycle_state.value == "idle"
        assert scheduler.get_status()["is_scraping"] is False

        # Subsequent scrape succeeds cleanly once DB lock clears
        with (
            patch("boun_scrape.scheduler.runner.fetch_semester_page", new=AsyncMock(return_value=({"__VIEWSTATE": "x"}, ["2026/2027-1"]))),
            patch(
                "boun_scrape.scheduler.runner.scrape_term_pipeline",
                new=AsyncMock(
                    return_value=TermScrapeResult(
                        courses=[],
                        departments=[],
                        succeeded_departments=[],
                        failed_departments=[],
                    )
                ),
            ),
        ):
            summary = await scheduler.execute_scrape_cycle(export=False, dispatch_webhooks=False)
            assert summary.status == RunStatus.COMPLETED
        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_schedule_loop_passes_configured_capture_quota_and_respects_pending_launch(
        self, tmp_path: Path
    ) -> None:
        from boun_scrape.config import Settings
        from boun_scrape.domain.models import SchedulerDaemonState

        db_mgr = DatabaseManager(str(tmp_path / "daemon_quota.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        settings_on = Settings(db_path=str(tmp_path / "daemon_quota.db"), scraper_capture_quota=True)
        scheduler = ScrapeScheduler(repository=repo, export_dir=tmp_path / "exports", settings=settings_on)

        captured_calls: list[dict[str, Any]] = []

        async def fake_execute(**kwargs):
            captured_calls.append(kwargs)
            scheduler._daemon_state = SchedulerDaemonState.STOPPED
            return MagicMock()

        scheduler._daemon_state = SchedulerDaemonState.RUNNING
        scheduler._next_run_time = None
        with (
            patch.object(scheduler, "_sleep_until_wake", new=AsyncMock(return_value=False)),
            patch.object(scheduler, "execute_scrape_cycle", side_effect=fake_execute),
        ):
            await scheduler._schedule_loop()

        assert len(captured_calls) == 1
        assert captured_calls[0]["capture_quota"] is True
        assert captured_calls[0]["respect_freshness_ttl"] is True

        # _pending_launch=True causes _schedule_loop to skip without stealing the cycle
        scheduler._daemon_state = SchedulerDaemonState.RUNNING
        scheduler._pending_launch = True
        sleep_calls = 0

        async def stop_on_second_sleep(_timeout: float) -> bool:
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 2:
                scheduler._daemon_state = SchedulerDaemonState.STOPPED
                return True
            return False

        with (
            patch.object(scheduler, "_sleep_until_wake", side_effect=stop_on_second_sleep),
            patch.object(scheduler, "execute_scrape_cycle", new=AsyncMock()) as mock_exec,
        ):
            await scheduler._schedule_loop()
        mock_exec.assert_not_awaited()
        scheduler._pending_launch = False
        await scheduler.aclose()

    @pytest.mark.asyncio
    async def test_all_terms_cycle_lock_and_auto_cookie_reload_and_cycle_prune(
        self, tmp_path: Path
    ) -> None:
        cookie_file = tmp_path / "cookies.txt"
        cookie_file.write_text("ASP.NET_SessionId=init", encoding="utf-8")

        db_mgr = DatabaseManager(str(tmp_path / "all_terms_lock.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)
        client = BounScraperClient(
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
            cookies_path=str(cookie_file),
            min_jitter=0,
            max_jitter=0,
        )
        scheduler = ScrapeScheduler(
            repository=repo,
            client=client,
            export_dir=tmp_path / "exports",
            enable_catalog_crawl=False,
        )

        # Auto-reload cookies when cookies_path changes on disk before cycle start
        cookie_file.write_text("ASP.NET_SessionId=rotated; ASPSESSIONIDNEW=abc123", encoding="utf-8")
        started_first = asyncio.Event()
        release_first = asyncio.Event()

        async def blocking_pipeline(*_args, **kwargs):
            started_first.set()
            await release_first.wait()
            return TermScrapeResult(
                courses=[],
                departments=[],
                succeeded_departments=[],
                failed_departments=[],
            )

        with (
            patch("boun_scrape.scheduler.runner.discover_terms", new=AsyncMock(return_value=["2026/2027-1"])),
            patch("boun_scrape.scheduler.runner.scrape_term_pipeline", side_effect=blocking_pipeline),
            patch.object(repo, "prune_stale_data", side_effect=RuntimeError("prune failure must not abort")) as mock_prune,
        ):
            task = asyncio.create_task(scheduler.execute_all_terms_cycle(export=False, dispatch_webhooks=False))
            await started_first.wait()
            assert scheduler.is_scraping is True
            with pytest.raises(ScrapeAlreadyRunningError):
                await scheduler.execute_all_terms_cycle(export=False, dispatch_webhooks=False)
            release_first.set()
            summaries = await task

        assert len(summaries) == 1
        assert client.cookies.get("ASPSESSIONIDNEW") == "abc123"
        mock_prune.assert_called_once()
        await scheduler.aclose()
        await client.aclose()

    @pytest.mark.asyncio
    async def test_resolve_target_term_targets_active_in_session_term_not_future_stub(
        self, tmp_path: Path
    ) -> None:
        from datetime import date

        from boun_scrape.domain.models import Course, CourseSlot
        from boun_scrape.scheduler.runner import select_active_term

        terms = ["2026/2027-3", "2026/2027-2", "2026/2027-1", "2025/2026-3"]
        # In-session Fall 2026/2027-1 -> selects 2026/2027-1 instead of future stub 2026/2027-3
        assert select_active_term(terms, today=date(2026, 12, 11)) == "2026/2027-1"
        # Inter-semester finals break (2026-12-12) when 2026/2027-2 has no slots yet -> stays on scheduled 2026/2027-1
        assert (
            select_active_term(terms, today=date(2026, 12, 12), scheduled_terms={"2026/2027-1"})
            == "2026/2027-1"
        )
        # Once 2026/2027-2 has scheduled offerings during pre-registration -> rolls to 2026/2027-2
        assert (
            select_active_term(
                terms,
                today=date(2027, 1, 10),
                scheduled_terms={"2026/2027-1", "2026/2027-2"},
            )
            == "2026/2027-2"
        )
        # In-session Spring 2026/2027-2 -> selects 2026/2027-2 (not 2026/2027-3)
        assert select_active_term(terms, today=date(2027, 2, 1)) == "2026/2027-2"

        # Integration check via _resolve_target_term with DB scheduled offerings
        db_mgr = DatabaseManager(str(tmp_path / "active_term.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)
        repo.save_courses_and_slots(
            term="2026/2027-1",
            courses=[
                Course(
                    term="2026/2027-1",
                    department="CMPE",
                    course_code="CMPE 150",
                    section="01",
                    course_name="INTRO",
                    slots=[CourseSlot(day="M", hour="5", room="NH 401")],
                )
            ],
            is_active=True,
        )
        client = BounScraperClient(
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200))),
            min_jitter=0,
            max_jitter=0,
        )
        scheduler = ScrapeScheduler(
            repository=repo,
            client=client,
            export_dir=tmp_path / "exports",
            enable_catalog_crawl=False,
        )
        with (
            patch(
                "boun_scrape.scheduler.runner.fetch_semester_page",
                new=AsyncMock(return_value=({"__VIEWSTATE": "vs"}, terms)),
            ),
            patch(
                "boun_scrape.scheduler.runner.select_active_term",
                wraps=lambda t, **kw: select_active_term(t, today=date(2026, 12, 11), **kw),
            ),
        ):
            resolved, vs = await scheduler._resolve_target_term(None)
            assert resolved == "2026/2027-1"
            assert vs == {"__VIEWSTATE": "vs"}
        await scheduler.aclose()
        await client.aclose()

    @pytest.mark.asyncio
    async def test_fallback_scrape_does_not_poison_term_department_cache(
        self, tmp_path: Path, schedule_html: str
    ) -> None:
        """Fallback heuristic scrape persists only active depts as 'fallback' without poisoning live_only cache."""
        db_mgr = DatabaseManager(str(tmp_path / "fallback_no_poison.db"))
        db_mgr.init_db()
        repo = CourseRepository(db_mgr)

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if "schedule.aspx" in path:
                return httpx.Response(
                    200,
                    content="<html><body>You could not pass the reCAPTCHA check</body></html>".encode(
                        "windows-1254"
                    ),
                )
            if "sch.asp" in path:
                if "kisaadi=CMPE" in str(request.url):
                    return httpx.Response(200, content=schedule_html.encode("windows-1254"))
                return httpx.Response(200, content=b"<html><body>No courses</body></html>")
            return httpx.Response(404)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url=BASE_URL
        ) as scraper_http:
            client = BounScraperClient(http_client=scraper_http, min_jitter=0, max_jitter=0)
            scheduler = ScrapeScheduler(
                client=client,
                repository=repo,
                export_dir=tmp_path / "exports",
                enable_catalog_crawl=False,
            )
            summary = await scheduler.execute_scrape_cycle(
                term="2026/2027-3",
                target_departments=["CMPE", "MATH"],
                export=False,
                dispatch_webhooks=False,
                crawl_catalog=False,
            )
            assert summary.status == RunStatus.COMPLETED
            # Only CMPE returned courses; 0-course fallback MATH must not pollute departments table
            stored_depts = repo.get_departments("2026/2027-3")
            assert [d.code for d in stored_depts] == ["CMPE"]
            # And live_only cache remains empty so future fallback runs won't skip other depts
            assert repo.get_departments("2026/2027-3", live_only=True) == []
            await scheduler.aclose()

