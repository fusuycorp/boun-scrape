"""Comprehensive API integration tests for all FastAPI endpoints."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
import pytest
from httpx import ASGITransport, AsyncClient

from boun_scrape.api.app import create_app
from boun_scrape.api.auth import get_current_user
from boun_scrape.api.deps import (
    get_course_repo_dep,
    get_db_manager_dep,
    get_log_buffer_dep,
    get_quota_service_dep,
    get_scrape_scheduler_dep,
    get_scraper_client_dep,
    get_settings_dep,
)
from boun_scrape.api.logging_buffer import LogBuffer
from boun_scrape.config import Settings
from boun_scrape.domain.events import ChangeType, CourseDeltaEvent
from boun_scrape.domain.models import (
    Course,
    CourseSlot,
    Department,
    QuotaRecord,
    RunStatus,
    ScrapeRunSummary,
)
from boun_scrape.scheduler.runner import ScrapeAlreadyRunningError, ScrapeScheduler
from boun_scrape.scraper.client import BounScraperClient
from boun_scrape.scraper.quota import QuotaService
from boun_scrape.storage.database import DatabaseManager
from boun_scrape.storage.repository import CourseRepository


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    """Create test settings with isolated database and export directory."""
    db_file = tmp_path / "test_api.db"
    export_dir = tmp_path / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        db_path=str(db_file),
        export_dir=str(export_dir),
        cookies_path=str(tmp_path / "cookies.txt"),
        recaptcha_token_path=str(tmp_path / "recaptcha_token.txt"),
        allowed_origins=["http://localhost:3000", "http://localhost:5173"],
    )


@pytest.fixture
def seeded_repo(test_settings: Settings) -> CourseRepository:
    """Initialize test database with sample courses, slots, departments, runs, and deltas."""
    db = DatabaseManager(test_settings.db_path)
    db.init_db()
    repo = CourseRepository(db)

    term = "2024/2025-1"
    depts = [
        Department(code="CMPE", name="Computer Engineering", bolum="BILGISAYAR MUHENDISLIGI"),
        Department(code="MATH", name="Mathematics", bolum="MATEMATIK"),
    ]
    repo.save_departments(term, depts)

    courses = [
        Course(
            term=term,
            department="CMPE",
            course_code="CMPE150",
            section="01",
            course_name="Introduction to Computing",
            instructor="Prof. Smith",
            credits=3.0,
            ects=6.0,
            slots=[
                CourseSlot(day="M", hour="12", room="NH101", slot_title="Lecture", instructor="Prof. Smith"),
                CourseSlot(day="W", hour="34", room="NH101", slot_title="Lecture", instructor="Prof. Smith"),
                CourseSlot(day="F", hour="56", room="LAB1", slot_title="PS", instructor="TA John"),
            ],
        ),
        Course(
            term=term,
            department="CMPE",
            course_code="CMPE250",
            section="01",
            course_name="Data Structures and Algorithms",
            instructor="Dr. Brown",
            credits=4.0,
            ects=7.0,
            slots=[
                CourseSlot(day="T", hour="12", room="KB433", slot_title="Lecture", instructor="Dr. Brown"),
                CourseSlot(day="Th", hour="12", room="KB433", slot_title="Lecture", instructor="Dr. Brown"),
            ],
        ),
        Course(
            term=term,
            department="MATH",
            course_code="MATH101",
            section="01",
            course_name="Calculus I",
            instructor="Dr. Taylor",
            credits=4.0,
            ects=7.0,
            slots=[
                CourseSlot(day="M", hour="34", room="M1100", slot_title="Lecture", instructor="Dr. Taylor"),
                CourseSlot(day="W", hour="12", room="M1100", slot_title="Lecture", instructor="Dr. Taylor"),
            ],
        ),
    ]
    repo.save_courses_and_slots(term, courses)

    # Scrape run
    run = ScrapeRunSummary(
        run_id="run_test_001",
        term=term,
        status=RunStatus.COMPLETED,
        total_departments=2,
        total_courses=3,
        total_slots=7,
        changes_detected=1,
        started_at="2026-08-15T01:00:00Z",
        completed_at="2026-08-15T01:05:00Z",
    )
    repo.save_scrape_run(run)

    # Delta
    delta = CourseDeltaEvent(
        change_type=ChangeType.MODIFIED,
        term=term,
        department="CMPE",
        course_code="CMPE150",
        section="01",
        timestamp="2026-08-15T01:02:00Z",
        old_value={"instructor": "Old Instructor"},
        new_value={"instructor": "Prof. Smith"},
        details='["instructor"]',
    )
    repo.save_deltas([delta], run_id="run_test_001")

    return repo


@pytest.fixture
def mock_quota_service() -> QuotaService:
    """Mock QuotaService for predictable responses."""
    svc = MagicMock(spec=QuotaService)
    svc.fetch_quota = AsyncMock(
        return_value=[
            QuotaRecord(
                department="CMPE",
                status="Open",
                quota="50",
                current="45",
                quota_numeric=50,
                current_numeric=45,
                is_consent=False,
                is_unlimited=False,
                available=5,
            )
        ]
    )
    svc.fetch_batch_quotas = AsyncMock(
        return_value={
            "CMPE 150.01": [
                QuotaRecord(
                    department="CMPE",
                    status="Open",
                    quota="50",
                    current="45",
                    quota_numeric=50,
                    current_numeric=45,
                    is_consent=False,
                    is_unlimited=False,
                    available=5,
                )
            ]
        }
    )
    return svc


@pytest.fixture
def mock_scraper_client() -> BounScraperClient:
    """Mock BounScraperClient for tests."""
    client = MagicMock(spec=BounScraperClient)
    client.reload_cookies = MagicMock(return_value={})
    return client


@pytest.fixture
def mock_scheduler(seeded_repo: CourseRepository, test_settings: Settings) -> ScrapeScheduler:
    """Mock ScrapeScheduler for trigger and status endpoints."""
    sched = MagicMock(spec=ScrapeScheduler)
    sched.is_scraping = False
    sched.is_running = True
    sched.get_status.return_value = {
        "is_running": True,
        "is_scraping": False,
        "interval_seconds": 3600,
        "cron_expression": None,
        "run_count": 1,
        "last_run_time": "2026-08-15T01:05:00Z",
        "next_run_time": "2026-08-15T02:05:00Z",
        "last_run_summary": {
            "run_id": "run_test_001",
            "term": "2024/2025-1",
            "status": "completed",
            "total_departments": 2,
            "total_courses": 3,
            "total_slots": 7,
            "changes_detected": 1,
            "started_at": "2026-08-15T01:00:00Z",
            "completed_at": "2026-08-15T01:05:00Z",
            "error_message": None,
        },
        "current_progress": {"completed": 3, "total": 12, "department": "CMPE"},
    }
    sched.execute_scrape_cycle = AsyncMock(
        return_value=ScrapeRunSummary(
            run_id="run_sync_001",
            term="2024/2025-1",
            status=RunStatus.COMPLETED,
            total_departments=2,
            total_courses=3,
            total_slots=7,
            changes_detected=0,
            started_at="2026-08-15T02:00:00Z",
            completed_at="2026-08-15T02:02:00Z",
        )
    )
    sched.stop = AsyncMock()
    sched.execute_all_terms_cycle = AsyncMock(return_value=[])
    return sched


@pytest.fixture
def test_log_buffer() -> LogBuffer:
    """Pre-populated LogBuffer fixture."""
    buf = LogBuffer(capacity=100)
    buf.add("INFO", "boun_scrape.scraper", "Scraping started")
    buf.add("WARNING", "boun_scrape.flow", "Minor rate limit delay")
    buf.add("ERROR", "boun_scrape.parser", "Parser failed on test item")
    return buf


@pytest.fixture
async def async_client(
    test_settings: Settings,
    seeded_repo: CourseRepository,
    mock_scraper_client: BounScraperClient,
    mock_quota_service: QuotaService,
    mock_scheduler: ScrapeScheduler,
    test_log_buffer: LogBuffer,
) -> AsyncClient:
    """Build test client with all dependency overrides wired."""
    app = create_app(settings=test_settings)

    db_mgr = DatabaseManager(test_settings.db_path)

    app.dependency_overrides[get_settings_dep] = lambda: test_settings
    app.dependency_overrides[get_db_manager_dep] = lambda: db_mgr
    app.dependency_overrides[get_course_repo_dep] = lambda: seeded_repo
    app.dependency_overrides[get_scraper_client_dep] = lambda: mock_scraper_client
    app.dependency_overrides[get_quota_service_dep] = lambda: mock_quota_service
    app.dependency_overrides[get_scrape_scheduler_dep] = lambda: mock_scheduler
    app.dependency_overrides[get_log_buffer_dep] = lambda: test_log_buffer
    app.dependency_overrides[get_current_user] = lambda: "admin"

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


class TestApiEndpoints:
    """Test suite covering all FastAPI routes and middleware."""

    @pytest.mark.asyncio
    async def test_health_check(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/")
        assert response.status_code == 200
        data = response.json()
        assert data == {
            "status": "ok",
            "service": "boun-scrape",
            "version": "0.2.0",
        }

    @pytest.mark.asyncio
    async def test_cors_headers(self, async_client: AsyncClient) -> None:
        headers = {"Origin": "http://localhost:3000"}
        response = await async_client.get("/", headers=headers)
        assert response.status_code == 200
        assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"

    @pytest.mark.asyncio
    async def test_get_terms(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/terms")
        assert response.status_code == 200
        terms = response.json()
        assert "2024/2025-1" in terms

    @pytest.mark.asyncio
    async def test_get_departments(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/departments")
        assert response.status_code == 200
        depts = response.json()
        codes = [d["code"] for d in depts]
        assert "CMPE" in codes
        assert "MATH" in codes

    @pytest.mark.asyncio
    async def test_get_departments_with_term_filter(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/departments?term=2024/2025-1")
        assert response.status_code == 200
        depts = response.json()
        assert len(depts) == 2

    @pytest.mark.asyncio
    async def test_get_departments_etag_caching(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/departments")
        assert response.status_code == 200
        etag = response.headers.get("etag")
        assert etag is not None
        assert etag.startswith('W/"')

        # Conditional GET with matching ETag returns 304
        cached_response = await async_client.get("/api/v1/departments", headers={"If-None-Match": etag})
        assert cached_response.status_code == 304

        # Conditional GET with non-matching ETag returns 200
        mismatch_response = await async_client.get("/api/v1/departments", headers={"If-None-Match": 'W/"mismatch"'})
        assert mismatch_response.status_code == 200

    @pytest.mark.asyncio
    async def test_get_terms_etag_caching(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/terms")
        assert response.status_code == 200
        etag = response.headers.get("etag")
        assert etag is not None
        assert etag.startswith('W/"')

        cached = await async_client.get("/api/v1/terms", headers={"If-None-Match": etag})
        assert cached.status_code == 304

        mismatch = await async_client.get("/api/v1/terms", headers={"If-None-Match": 'W/"mismatch"'})
        assert mismatch.status_code == 200

    @pytest.mark.asyncio
    async def test_get_stats(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/stats")
        assert response.status_code == 200
        data = response.json()
        assert data["total_courses"] == 3
        assert data["total_departments"] == 2
        assert data["total_terms"] == 1
        assert data["total_slots"] == 7
        assert data["last_scraped"] == "2026-08-15T01:05:00Z"
        assert "last_cached_departments_at" in data

    @pytest.mark.asyncio
    async def test_get_courses_pagination(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses?page=1&size=2")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 3
        assert data["page"] == 1
        assert data["size"] == 2
        assert data["pages"] == 2
        assert len(data["items"]) == 2

    @pytest.mark.asyncio
    async def test_get_courses_etag_caching(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses?department=CMPE")
        assert response.status_code == 200
        etag = response.headers.get("etag")
        assert etag is not None
        assert etag.startswith('W/"')

        # Conditional GET with matching ETag returns 304
        cached_response = await async_client.get("/api/v1/courses?department=CMPE", headers={"If-None-Match": etag})
        assert cached_response.status_code == 304

        # Conditional GET with non-matching ETag returns 200
        mismatch_response = await async_client.get("/api/v1/courses?department=CMPE", headers={"If-None-Match": 'W/"mismatch"'})
        assert mismatch_response.status_code == 200

    @pytest.mark.asyncio
    async def test_get_courses_filter_by_department(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses?department=CMPE")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 2
        for item in data["items"]:
            assert item["department"] == "CMPE"

    @pytest.mark.asyncio
    async def test_get_courses_filter_by_code(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses?course_code=150")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["items"][0]["course_code"] == "CMPE150"

    @pytest.mark.asyncio
    async def test_get_courses_filter_by_instructor(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses?instructor=Smith")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["items"][0]["instructor"] == "Prof. Smith"

    @pytest.mark.asyncio
    async def test_get_courses_filter_by_day_and_room(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses?day=M&room=NH101")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["items"][0]["course_code"] == "CMPE150"

    @pytest.mark.asyncio
    async def test_get_courses_filter_by_hour_and_slot_title(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses?hour=56&slot_title=PS")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["items"][0]["course_code"] == "CMPE150"

    @pytest.mark.asyncio
    async def test_get_courses_keyword_search(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses?keyword=Calculus")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["items"][0]["course_code"] == "MATH101"

    @pytest.mark.asyncio
    async def test_get_course_by_id_found(self, async_client: AsyncClient, seeded_repo: CourseRepository) -> None:
        courses = seeded_repo.get_courses_by_term("2024/2025-1")
        target_id = courses[0].id
        response = await async_client.get(f"/api/v1/courses/{target_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["id"] == target_id
        assert len(data["slots"]) > 0
        assert data["instructors"] == ["Prof. Smith"]

    @pytest.mark.asyncio
    async def test_get_course_by_id_not_found(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/courses/999999")
        assert response.status_code == 404
        data = response.json()
        assert "not found" in data["detail"].lower()

    @pytest.mark.asyncio
    async def test_get_quota(self, async_client: AsyncClient, mock_quota_service: QuotaService) -> None:
        response = await async_client.get("/api/v1/quota?abbr=CMPE&code=150&section=01")
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["department"] == "CMPE"
        assert data[0]["available"] == 5
        mock_quota_service.fetch_quota.assert_called_once()

    @pytest.mark.asyncio
    async def test_post_quota_batch(self, async_client: AsyncClient, mock_quota_service: QuotaService) -> None:
        payload = {
            "items": [
                {"term": "2024/2025-1", "abbr": "CMPE", "code": "150", "section": "01"}
            ],
            "concurrency": 3,
            "bypass_cache": True,
        }
        response = await async_client.post("/api/v1/quota/batch", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert "CMPE 150.01" in data
        assert len(data["CMPE 150.01"]) == 1
        mock_quota_service.fetch_batch_quotas.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_deltas(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/feeds/deltas?term=2024/2025-1")
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["course_code"] == "CMPE150"
        assert data[0]["change_type"] == "MODIFIED"
        assert data[0]["department"] == "CMPE"

        # Department filtering on feeds
        cmpe_resp = await async_client.get("/api/v1/feeds/deltas?term=2024/2025-1&department=CMPE")
        assert cmpe_resp.status_code == 200
        assert len(cmpe_resp.json()) == 1

        math_resp = await async_client.get("/api/v1/feeds/deltas?term=2024/2025-1&department=MATH")
        assert math_resp.status_code == 200
        assert len(math_resp.json()) == 0

    @pytest.mark.asyncio
    async def test_get_deltas_after_timestamp_filter(
        self, async_client: AsyncClient, seeded_repo: CourseRepository
    ) -> None:
        with seeded_repo.db.connection() as conn:
            conn.execute("UPDATE course_deltas SET created_at = '2000-01-01 00:00:00'")
            conn.commit()

        response = await async_client.get(
            "/api/v1/feeds/deltas?term=2024/2025-1&after_timestamp=2099-01-01 00:00:00"
        )
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    async def test_get_quota_snapshots(
        self, async_client: AsyncClient, seeded_repo: CourseRepository
    ) -> None:
        seeded_repo.save_quota_snapshots(
            term="2024/2025-1",
            course_code="CMPE 150",
            section="01",
            records=[
                QuotaRecord(department="CMPE", status="Open", quota="30", current="20", available=10),
            ],
        )

        response = await async_client.get("/api/v1/feeds/quota-snapshots?term=2024/2025-1")
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["course_code"] == "CMPE 150"
        assert data[0]["department"] == "CMPE"
        assert data[0]["available"] == 10

        with seeded_repo.db.connection() as conn:
            conn.execute("UPDATE quota_snapshots SET captured_at = '2000-01-01 00:00:00'")
            conn.commit()

        filtered = await async_client.get(
            "/api/v1/feeds/quota-snapshots?term=2024/2025-1&after_timestamp=2099-01-01 00:00:00"
        )
        assert filtered.status_code == 200
        assert filtered.json() == []

    @pytest.mark.asyncio
    async def test_feed_deltas_etag_and_ordering(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/feeds/deltas?term=2024/2025-1&order=asc")
        assert response.status_code == 200
        etag = response.headers.get("etag")
        assert etag is not None

        cached = await async_client.get("/api/v1/feeds/deltas?term=2024/2025-1&order=asc", headers={"If-None-Match": etag})
        assert cached.status_code == 304

    @pytest.mark.asyncio
    async def test_feed_quota_snapshots_etag_and_ordering(
        self, async_client: AsyncClient, seeded_repo: CourseRepository
    ) -> None:
        seeded_repo.save_quota_snapshots(
            term="2024/2025-1",
            course_code="MATH 101",
            section="01",
            records=[QuotaRecord(department="MATH", status="Open", quota="50", current="40")],
        )
        response = await async_client.get("/api/v1/feeds/quota-snapshots?term=2024/2025-1&order=asc")
        assert response.status_code == 200
        etag = response.headers.get("etag")
        assert etag is not None

        cached = await async_client.get("/api/v1/feeds/quota-snapshots?term=2024/2025-1&order=asc", headers={"If-None-Match": etag})
        assert cached.status_code == 304

    @pytest.mark.asyncio
    async def test_get_scrape_runs(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/feeds/runs?term=2024/2025-1")
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["run_id"] == "run_test_001"
        assert data[0]["status"] == "completed"

    @pytest.mark.asyncio
    async def test_download_export_json(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/feeds/exports/2024_2025-1/json")
        assert response.status_code == 200
        assert "application/json" in response.headers["content-type"]
        assert len(response.json()) == 3

    @pytest.mark.asyncio
    async def test_download_export_csv(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/feeds/exports/2024_2025-1/csv")
        assert response.status_code == 200
        assert "text/csv" in response.headers["content-type"]
        assert "course_code" in response.text

    @pytest.mark.asyncio
    async def test_download_export_sqlite(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/feeds/exports/2024_2025-1/sqlite")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/vnd.sqlite3"
        assert len(response.content) > 0

    @pytest.mark.asyncio
    async def test_download_export_invalid_format(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/feeds/exports/2024_2025-1/xml")
        assert response.status_code == 400
        assert "unsupported format" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_download_export_nonexistent_term(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/feeds/exports/1990_1991-1/json")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_download_export_hyphenated_term_format(self, async_client: AsyncClient) -> None:
        """Verify export downloads work when requesting hyphenated term formats like 2024-2025-1."""
        response = await async_client.get("/api/v1/feeds/exports/2024-2025-1/json")
        assert response.status_code == 200
        assert "application/json" in response.headers["content-type"]
        assert len(response.json()) == 3

    @pytest.mark.asyncio
    async def test_trigger_scrape_background(self, async_client: AsyncClient) -> None:
        payload = {"term": "2024/2025-1", "background": True}
        response = await async_client.post("/api/v1/scraper/trigger", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "triggered"

    @pytest.mark.asyncio
    async def test_trigger_scrape_sync(self, async_client: AsyncClient) -> None:
        payload = {"term": "2024/2025-1", "background": False}
        response = await async_client.post("/api/v1/scraper/trigger", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["run_id"] == "run_sync_001"
        assert data["status"] == "completed"

    @pytest.mark.asyncio
    async def test_trigger_scrape_all_terms(
        self, async_client: AsyncClient, mock_scheduler: ScrapeScheduler
    ) -> None:
        payload = {"all_terms": True}
        response = await async_client.post("/api/v1/scraper/trigger", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "triggered"
        assert data["all_terms"] is True

    @pytest.mark.asyncio
    async def test_trigger_scrape_conflict(self, async_client: AsyncClient, mock_scheduler: ScrapeScheduler) -> None:
        mock_scheduler.is_scraping = True
        payload = {"term": "2024/2025-1", "background": True}
        response = await async_client.post("/api/v1/scraper/trigger", json=payload)
        assert response.status_code == 409
        assert "already in progress" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_scraper_status(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/scraper/status")
        assert response.status_code == 200
        data = response.json()
        assert data["is_running"] is True
        assert data["run_count"] == 1
        assert data["current_progress"] == {"completed": 3, "total": 12, "department": "CMPE"}

    @pytest.mark.asyncio
    async def test_scraper_stop(self, async_client: AsyncClient, mock_scheduler: ScrapeScheduler) -> None:
        response = await async_client.post("/api/v1/scraper/stop")
        assert response.status_code == 200
        assert response.json()["status"] == "stopped"
        mock_scheduler.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_scraper_logs(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/api/v1/scraper/logs?limit=10")
        assert response.status_code == 200
        logs = response.json()
        assert len(logs) == 3

        # Filter by ERROR level
        err_resp = await async_client.get("/api/v1/scraper/logs?level=ERROR")
        assert err_resp.status_code == 200
        err_logs = err_resp.json()
        assert len(err_logs) == 1
        assert err_logs[0]["level"] == "ERROR"

    @pytest.mark.asyncio
    async def test_scraper_logs_clear(self, async_client: AsyncClient, test_log_buffer: LogBuffer) -> None:
        response = await async_client.get("/api/v1/scraper/logs?clear=true")
        assert response.status_code == 200
        assert len(response.json()) == 3
        assert len(test_log_buffer) == 0

        second_response = await async_client.get("/api/v1/scraper/logs")
        assert second_response.json() == []

    @pytest.mark.asyncio
    async def test_scraper_config_round_trip(
        self,
        async_client: AsyncClient,
        test_settings: Settings,
        mock_scraper_client: BounScraperClient,
    ) -> None:
        empty_response = await async_client.get("/api/v1/scraper/config")
        assert empty_response.status_code == 200
        assert empty_response.json() == {"cookie_loaded": False, "recaptcha_loaded": False}

        update_response = await async_client.post(
            "/api/v1/scraper/config", json={"cookies": "ASP.NET_SessionId=abc123"}
        )
        assert update_response.status_code == 200
        assert update_response.json()["status"] == "ok"
        assert Path(test_settings.cookies_path).read_text() == "ASP.NET_SessionId=abc123"
        mock_scraper_client.reload_cookies.assert_called_once()

        loaded_response = await async_client.get("/api/v1/scraper/config")
        assert loaded_response.json() == {"cookie_loaded": True, "recaptcha_loaded": False}

    @pytest.mark.asyncio
    async def test_scraper_config_curl_command_parsing(
        self,
        async_client: AsyncClient,
        test_settings: Settings,
        mock_scraper_client: BounScraperClient,
    ) -> None:
        curl_cmd = (
            "curl 'https://registration.bogazici.edu.tr/BUIS/General/schedule.aspx?p=semester' \\\n"
            "  -b 'ASP.NET_SessionId=sess999; ASPSESSIONIDAQQCCDAD=token888' \\\n"
            "  --data-raw '__VIEWSTATE=view1&ctl00$cphMainContent$gRecResp=recaptcha_secret_token_123'"
        )

        update_response = await async_client.post(
            "/api/v1/scraper/config", json={"cookies": curl_cmd}
        )
        assert update_response.status_code == 200
        data = update_response.json()
        assert data["status"] == "ok"
        assert data["cookie_loaded"] is True
        assert data["recaptcha_loaded"] is True
        assert "Cookies and reCAPTCHA token extracted" in data["message"]

        assert Path(test_settings.cookies_path).read_text() == "ASP.NET_SessionId=sess999; ASPSESSIONIDAQQCCDAD=token888"
        assert Path(test_settings.recaptcha_token_path).read_text() == "recaptcha_secret_token_123"

        status_response = await async_client.get("/api/v1/scraper/config")
        assert status_response.json() == {"cookie_loaded": True, "recaptcha_loaded": True}

    @pytest.mark.asyncio
    async def test_schedule_config_get_and_update(
        self,
        async_client: AsyncClient,
        mock_scheduler: ScrapeScheduler,
    ) -> None:
        get_res = await async_client.get("/api/v1/scraper/schedule")
        assert get_res.status_code == 200
        data = get_res.json()
        assert data["interval_seconds"] == 3600
        assert data["is_running"] is True

        post_res = await async_client.post(
            "/api/v1/scraper/schedule",
            json={
                "interval_seconds": 7200,
                "cron_expression": "0 */4 * * *",
                "default_term": "2026/2027-1",
            },
        )
        assert post_res.status_code == 200
        mock_scheduler.update_config.assert_called_once_with(
            interval_seconds=7200,
            cron_expression="0 */4 * * *",
            default_term="2026/2027-1",
        )

    @pytest.mark.asyncio
    async def test_scheduler_daemon_start_and_stop(
        self,
        async_client: AsyncClient,
        mock_scheduler: ScrapeScheduler,
    ) -> None:
        start_res = await async_client.post("/api/v1/scraper/start-daemon")
        assert start_res.status_code == 200
        assert start_res.json()["status"] == "started"

        stop_res = await async_client.post("/api/v1/scraper/stop-daemon")
        assert stop_res.status_code == 200
        assert stop_res.json()["status"] == "stopped"

    @pytest.mark.asyncio
    async def test_scraper_trigger_with_term_and_options(
        self,
        async_client: AsyncClient,
        mock_scheduler: ScrapeScheduler,
    ) -> None:
        res = await async_client.post(
            "/api/v1/scraper/trigger",
            json={
                "term": "2026/2027-1",
                "export": True,
                "dispatch_webhooks": False,
                "capture_quota": True,
                "departments": ["CMPE", "MATH"],
                "skip_already_scraped": True,
                "background": True,
            },
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "triggered"
        assert data["term"] == "2026/2027-1"
        assert data["departments"] == ["CMPE", "MATH"]
        assert data["skip_already_scraped"] is True

    @pytest.mark.asyncio
    async def test_scraper_coverage_endpoint(
        self,
        async_client: AsyncClient,
        seeded_repo: CourseRepository,
    ) -> None:
        res = await async_client.get("/api/v1/scraper/coverage?term=2024/2025-1")
        assert res.status_code == 200
        data = res.json()
        assert data["term"] == "2024/2025-1"
        assert "total_departments" in data
        assert "departments" in data
        assert isinstance(data["departments"], list)

    @pytest.mark.asyncio
    async def test_scraper_master_coverage_endpoint(
        self,
        async_client: AsyncClient,
        seeded_repo: CourseRepository,
    ) -> None:
        res = await async_client.get("/api/v1/scraper/coverage/master")
        assert res.status_code == 200
        data = res.json()
        assert "total_terms" in data
        assert "total_departments" in data
        assert "completed_departments" in data
        assert "failed_departments" in data
        assert "pending_departments" in data
        assert "total_courses" in data
        assert "percent_complete" in data
        assert "terms" in data
        assert isinstance(data["terms"], list)

    @pytest.mark.asyncio
    async def test_trigger_scrape_failed_only_payload(
        self,
        async_client: AsyncClient,
        seeded_repo: CourseRepository,
    ) -> None:
        # Background single-term failed-only
        res = await async_client.post(
            "/api/v1/scraper/trigger",
            json={"term": "2024/2025-1", "failed_only": True, "background": True},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "triggered"
        assert data["failed_only"] is True

        # All-terms failed-only
        res_all = await async_client.post(
            "/api/v1/scraper/trigger",
            json={"all_terms": True, "failed_only": True, "background": True},
        )
        assert res_all.status_code == 200
        data_all = res_all.json()
        assert data_all["status"] == "triggered"
        assert data_all["all_terms"] is True
        assert data_all["failed_only"] is True

    @pytest.mark.asyncio
    async def test_security_headers_present(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/")
        assert response.status_code == 200
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"

    @pytest.mark.asyncio
    async def test_real_scheduler_daemon_lifecycle_via_api(
        self,
        test_settings: Settings,
        seeded_repo: CourseRepository,
        mock_scraper_client: BounScraperClient,
        mock_quota_service: QuotaService,
        test_log_buffer: LogBuffer,
    ) -> None:
        """Verify start-daemon, update-schedule while active, and stop-daemon with real ScrapeScheduler."""
        real_scheduler = ScrapeScheduler(
            interval_seconds=3600,
            client=mock_scraper_client,
            repository=seeded_repo,
            settings=test_settings,
        )
        app = create_app(settings=test_settings)
        db_mgr = DatabaseManager(test_settings.db_path)
        app.dependency_overrides[get_settings_dep] = lambda: test_settings
        app.dependency_overrides[get_db_manager_dep] = lambda: db_mgr
        app.dependency_overrides[get_course_repo_dep] = lambda: seeded_repo
        app.dependency_overrides[get_scraper_client_dep] = lambda: mock_scraper_client
        app.dependency_overrides[get_quota_service_dep] = lambda: mock_quota_service
        app.dependency_overrides[get_scrape_scheduler_dep] = lambda: real_scheduler
        app.dependency_overrides[get_log_buffer_dep] = lambda: test_log_buffer
        app.dependency_overrides[get_current_user] = lambda: "admin"

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                # 1. Start daemon loop
                start_res = await client.post("/api/v1/scraper/start-daemon")
                assert start_res.status_code == 200
                start_data = start_res.json()
                assert start_data["status"] == "started"
                assert start_data["is_running"] is True
                assert real_scheduler.is_running is True

                # 2. Update schedule config while running (exercises task restart in event loop)
                update_res = await client.post(
                    "/api/v1/scraper/schedule",
                    json={"interval_seconds": 7200, "cron_expression": None, "default_term": None},
                )
                assert update_res.status_code == 200
                update_data = update_res.json()
                assert update_data["interval_seconds"] == 7200
                assert update_data["is_running"] is True
                assert real_scheduler.interval_seconds == 7200
                assert real_scheduler.is_running is True

                # 3. Stop daemon loop
                stop_res = await client.post("/api/v1/scraper/stop-daemon")
                assert stop_res.status_code == 200
                stop_data = stop_res.json()
                assert stop_data["status"] == "stopped"
                assert stop_data["is_running"] is False
                assert real_scheduler.is_running is False
            finally:
                await real_scheduler.stop()

    @pytest.mark.asyncio
    async def test_schedule_invalid_cron_rejected(
        self,
        async_client: AsyncClient,
    ) -> None:
        """Verify that malformed cron expressions are rejected with 422."""
        res = await async_client.post(
            "/api/v1/scraper/schedule",
            json={"interval_seconds": 3600, "cron_expression": "not a valid cron", "default_term": None},
        )
        assert res.status_code == 422

    @pytest.mark.asyncio
    async def test_batch_quota_max_length_enforced(
        self,
        async_client: AsyncClient,
    ) -> None:
        """Verify that batch quota requests exceeding 200 items are rejected with 422."""
        too_many_items = [
            {"term": "2024/2025-1", "abbr": "CMPE", "code": "150", "section": f"{i:02d}"}
            for i in range(201)
        ]
        res = await async_client.post(
            "/api/v1/quota/batch",
            json={"items": too_many_items, "concurrency": 5},
        )
        assert res.status_code == 422

    @pytest.mark.asyncio
    async def test_lifespan_graceful_cleanup(self, test_settings: Settings) -> None:
        """Verify that lifespan teardown invokes cleanup_shared_resources."""
        from boun_scrape.api.app import lifespan
        from boun_scrape.api.deps import _get_shared_scheduler, cleanup_shared_resources

        app = create_app(settings=test_settings)
        async with lifespan(app):
            # Instantiate shared scheduler
            scheduler = _get_shared_scheduler()
            scheduler.start()
            assert scheduler.is_running is True

        # After exiting lifespan context, scheduler must be stopped and cache cleared
        assert scheduler.is_running is False
        assert _get_shared_scheduler.cache_info().currsize == 0

    @pytest.mark.asyncio
    async def test_course_content_syllabus_catalog_and_corpus_endpoints(
        self, async_client: AsyncClient, seeded_repo: CourseRepository
    ) -> None:
        from boun_scrape.domain.dto import CourseFilterParams
        from boun_scrape.domain.models import CatalogDescription, CourseSyllabus

        courses, _ = seeded_repo.get_courses(CourseFilterParams(term="2024/2025-1", size=10))
        cmpe150 = next(c for c in courses if c.course_code == "CMPE150")
        syl_url = "https://registration.bogazici.edu.tr/scripts/instructor/CMPE15001.PDF"
        cmpe150.desc_url = "https://registration.bogazici.edu.tr/scripts/schedule/coursedescription.asp?course=CMPE150"
        cmpe150.syllabus_url = syl_url
        cmpe150.syllabus_hash = "abc123sha"
        cmpe150.catalog_hash = "cat789sha"
        seeded_repo.save_courses_and_slots("2024/2025-1", [cmpe150], scraped_departments=["CMPE"])
        seeded_repo.save_syllabi(
            [
                CourseSyllabus(
                    syllabus_url=syl_url,
                    content_type="application/pdf",
                    byte_size=10,
                    sha256="abc123sha",
                    raw_content=b"%PDF-hello",
                    extracted_text="Extracted CMPE150 syllabus text",
                )
            ]
        )
        seeded_repo.save_catalog_descriptions(
            [
                CatalogDescription(
                    course_code="CMPE150",
                    display_code="CMPE 150",
                    title="Introduction to Computing",
                    en_url="https://bogazici.edu.tr/en/pages/lisans-programlari/527",
                    en_text="Introduction to programming concepts.",
                    canonical_text="Introduction to programming concepts.",
                    content_hash="cat789sha",
                )
            ]
        )

        # 1. Combined content endpoint for boun-archive
        content_res = await async_client.get(f"/api/v1/courses/{cmpe150.id}/content")
        assert content_res.status_code == 200
        cdata = content_res.json()
        assert cdata["syllabus_url"] == syl_url
        assert cdata["syllabus_text"] == "Extracted CMPE150 syllabus text"
        assert cdata["catalog_text"] == "Introduction to programming concepts."

        # 2. Raw syllabus binary endpoint + ETag 304 + 404 when absent
        syl_res = await async_client.get(f"/api/v1/courses/{cmpe150.id}/syllabus")
        assert syl_res.status_code == 200
        assert syl_res.content == b"%PDF-hello"
        assert syl_res.headers["content-type"] == "application/pdf"
        etag = syl_res.headers["etag"]
        syl_304 = await async_client.get(
            f"/api/v1/courses/{cmpe150.id}/syllabus", headers={"If-None-Match": etag}
        )
        assert syl_304.status_code == 304

        math101 = next(c for c in courses if c.course_code == "MATH101")
        assert (await async_client.get(f"/api/v1/courses/{math101.id}/syllabus")).status_code == 404

        # 3. Catalog endpoint (normalizes space) + 404
        cat_res = await async_client.get("/api/v1/catalog/CMPE%20150")
        assert cat_res.status_code == 200
        assert cat_res.json()["course_code"] == "CMPE150"
        assert (await async_client.get("/api/v1/catalog/NONE999")).status_code == 404

        # 4. Corpus export feed endpoint
        corpus_res = await async_client.get("/api/v1/feeds/exports/2024_2025-1/corpus")
        assert corpus_res.status_code == 200
        corpus_items = corpus_res.json()
        cmpe_entry = next(x for x in corpus_items if x["course_code"] == "CMPE150")
        assert cmpe_entry["syllabus_text"] == "Extracted CMPE150 syllabus text"
        assert cmpe_entry["catalog_text"] == "Introduction to programming concepts."

    @pytest.mark.asyncio
    async def test_syllabus_download_xss_hardening_and_shared_scheduler_catalog_wiring(
        self, async_client: AsyncClient, seeded_repo: CourseRepository
    ) -> None:
        from boun_scrape.api.deps import _get_shared_scheduler, cleanup_shared_resources
        from boun_scrape.domain.dto import CourseFilterParams
        from boun_scrape.domain.models import CourseSyllabus

        courses, _ = seeded_repo.get_courses(CourseFilterParams(term="2024/2025-1", size=10))
        cmpe150 = next(c for c in courses if c.course_code == "CMPE150")
        xss_url = "https://registration.bogazici.edu.tr/scripts/instructor/XSS.html"
        cmpe150.syllabus_url = xss_url
        seeded_repo.save_courses_and_slots("2024/2025-1", [cmpe150], scraped_departments=["CMPE"])
        seeded_repo.save_syllabi(
            [
                CourseSyllabus(
                    syllabus_url=xss_url,
                    content_type="text/html; charset=utf-8",
                    byte_size=25,
                    sha256="xsssha",
                    raw_content=b"<script>alert(1)</script>",
                    extracted_text="alert(1)",
                )
            ]
        )

        res = await async_client.get(f"/api/v1/courses/{cmpe150.id}/syllabus")
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/octet-stream")
        assert "attachment" in res.headers["content-disposition"]
        assert "sandbox" in res.headers["content-security-policy"]
        assert res.headers["x-content-type-options"] == "nosniff"

        scheduler = _get_shared_scheduler()
        try:
            assert scheduler._enable_catalog_crawl is True
        finally:
            await cleanup_shared_resources()

    @pytest.mark.asyncio
    async def test_concurrent_background_trigger_returns_409_without_toctou_and_syllabus_rate_limit(
        self, test_settings: Settings, seeded_repo: CourseRepository
    ) -> None:
        import asyncio
        from boun_scrape.domain.dto import CourseFilterParams
        from boun_scrape.domain.models import CourseSyllabus

        started = asyncio.Event()
        release = asyncio.Event()

        class _SlowScheduler:
            def __init__(self) -> None:
                self._is_scraping = False
                self._pending_launch = False
                self._tasks: list[asyncio.Task] = []

            @property
            def is_scraping(self) -> bool:
                return self._is_scraping or self._pending_launch

            def trigger_background_cycle(self, coro_factory):
                if self.is_scraping:
                    raise ScrapeAlreadyRunningError("Already running")
                self._pending_launch = True

                async def _run():
                    try:
                        self._pending_launch = False
                        self._is_scraping = True
                        started.set()
                        await release.wait()
                    finally:
                        self._is_scraping = False

                task = asyncio.create_task(_run())
                self._tasks.append(task)
                return task

        slow_sched = _SlowScheduler()
        app = create_app(settings=test_settings)
        app.state.feeds_rate_limiter.max_requests = 2
        app.dependency_overrides[get_settings_dep] = lambda: test_settings
        app.dependency_overrides[get_course_repo_dep] = lambda: seeded_repo
        app.dependency_overrides[get_scrape_scheduler_dep] = lambda: slow_sched
        app.dependency_overrides[get_current_user] = lambda: "admin"

        courses, _ = seeded_repo.get_courses(CourseFilterParams(term="2024/2025-1", size=10))
        cmpe150 = next(c for c in courses if c.course_code == "CMPE150")
        syl_url = "https://registration.bogazici.edu.tr/scripts/instructor/RL.PDF"
        cmpe150.syllabus_url = syl_url
        seeded_repo.save_courses_and_slots("2024/2025-1", [cmpe150], scraped_departments=["CMPE"])
        seeded_repo.save_syllabi(
            [
                CourseSyllabus(
                    syllabus_url=syl_url,
                    content_type="application/pdf",
                    byte_size=4,
                    sha256="rlsha",
                    raw_content=b"%PDF",
                    extracted_text="rl",
                )
            ]
        )

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r1, r2 = await asyncio.gather(
                client.post("/api/v1/scraper/trigger", json={"background": True}),
                client.post("/api/v1/scraper/trigger", json={"background": True}),
            )
            release.set()
            if slow_sched._tasks:
                await asyncio.gather(*slow_sched._tasks)
            assert sorted([r1.status_code, r2.status_code]) == [200, 409]

            assert (await client.get(f"/api/v1/courses/{cmpe150.id}/syllabus")).status_code == 200
            assert (await client.get(f"/api/v1/courses/{cmpe150.id}/syllabus")).status_code == 200
            assert (await client.get(f"/api/v1/courses/{cmpe150.id}/syllabus")).status_code == 429

    @pytest.mark.asyncio
    async def test_download_export_json_skips_raw_blobs_and_extra_files(
        self,
        test_settings: Settings,
        seeded_repo: CourseRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """P1-16: JSON/CSV export uses export_single_term and never loads raw syllabus BLOBs or writes extra formats."""
        calls: list[bool] = []
        orig_get_syllabi = seeded_repo.get_syllabi_by_urls

        def spy_get_syllabi(urls, *, include_raw_bytes=False):
            calls.append(include_raw_bytes)
            return orig_get_syllabi(urls, include_raw_bytes=include_raw_bytes)

        monkeypatch.setattr(seeded_repo, "get_syllabi_by_urls", spy_get_syllabi)

        app = create_app(settings=test_settings)
        app.dependency_overrides[get_settings_dep] = lambda: test_settings
        app.dependency_overrides[get_course_repo_dep] = lambda: seeded_repo
        app.dependency_overrides[get_current_user] = lambda: "admin"

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.get("/api/v1/feeds/exports/2024_2025-1/json")
            assert res.status_code == 200
            assert len(res.json()) == 3

        assert calls == []
        export_files = {p.name for p in Path(test_settings.export_dir).iterdir()}
        assert export_files == {"courses_2024_2025-1.json"}

    @pytest.mark.asyncio
    async def test_schedule_empty_cron_clears_while_null_preserves(
        self,
        test_settings: Settings,
        seeded_repo: CourseRepository,
        mock_scraper_client: BounScraperClient,
    ) -> None:
        """P2: cron_expression='' clears cron to None, while cron_expression=None keeps partial-update semantics."""
        real_scheduler = ScrapeScheduler(
            client=mock_scraper_client,
            repository=seeded_repo,
            settings=test_settings,
            interval_seconds=3600,
            cron_expression="0 */4 * * *",
        )
        app = create_app(settings=test_settings)
        app.dependency_overrides[get_settings_dep] = lambda: test_settings
        app.dependency_overrides[get_scrape_scheduler_dep] = lambda: real_scheduler
        app.dependency_overrides[get_current_user] = lambda: "admin"

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Partial update with cron_expression=None preserves existing cron
            res_null = await client.post(
                "/api/v1/scraper/schedule",
                json={"interval_seconds": 1800, "cron_expression": None},
            )
            assert res_null.status_code == 200
            assert res_null.json()["cron_expression"] == "0 */4 * * *"
            assert real_scheduler.cron_expression == "0 */4 * * *"

            # Explicit empty string clears cron_expression to None
            res_clear = await client.post(
                "/api/v1/scraper/schedule",
                json={"interval_seconds": 1800, "cron_expression": ""},
            )
            assert res_clear.status_code == 200
            assert res_clear.json()["cron_expression"] is None
            assert real_scheduler.cron_expression is None


