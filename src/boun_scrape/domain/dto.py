"""Data Transfer Objects (DTOs) for API and serialization boundaries."""

from typing import Any, Generic, TypeVar
import croniter
from pydantic import BaseModel, Field, field_validator, model_validator

from boun_scrape.domain.events import ChangeType, CourseDeltaEvent
from boun_scrape.domain.models import (
    CatalogDescription,
    Course,
    CourseSlot,
    CourseSyllabus,
    Department,
    DepartmentStatus,
    QuotaRecord,
    QuotaSnapshot,
    RunStatus,
    ScrapeRunSummary,
    SessionType,
)

T = TypeVar("T")


class CourseSlotDTO(BaseModel):
    """Slot DTO for serialized course sessions."""

    id: int | None = None
    course_id: int | None = None
    day: str
    hour: str
    room: str
    session_type: SessionType = SessionType.CLASS
    slot_order: int = 0
    slot_title: str | None = None
    instructor: str | None = None


class CourseDTO(BaseModel):
    """Course DTO for API responses and export feeds."""

    id: int | None = None
    term: str
    department: str
    course_code: str
    section: str
    course_name: str
    instructor: str = ""
    instructors: list[str] = Field(default_factory=list)
    credits: float = 0.0
    ects: float = 0.0
    delivery_method: str = ""
    exam_location: str = ""
    exam_date: str = ""
    sl: str = ""
    required_for: str = ""
    departments: str = ""
    slots: list[CourseSlotDTO] = Field(default_factory=list)
    raw_code: str | None = None
    desc_url: str = ""
    description_link_url: str = ""
    syllabus_url: str = ""
    syllabus_hash: str = ""
    catalog_hash: str = ""
    has_syllabus: bool = False

    @model_validator(mode="after")
    def _sync_instructors(self) -> "CourseDTO":
        if not self.instructors and self.instructor:
            self.instructors = [s.strip() for s in self.instructor.split(",") if s.strip()]
        elif self.instructors and not self.instructor:
            self.instructor = ", ".join(self.instructors)
        if not self.has_syllabus and (self.syllabus_url or self.syllabus_hash):
            self.has_syllabus = True
        return self


class CatalogDescriptionDTO(BaseModel):
    """Merged EN/TR university catalog description for a course code."""

    course_code: str
    display_code: str = ""
    title: str = ""
    en_url: str = ""
    tr_url: str = ""
    en_text: str = ""
    tr_text: str = ""
    canonical_text: str = ""
    content_hash: str = ""
    updated_at: str | None = None


class CourseContentDTO(BaseModel):
    """Combined links, extracted syllabus text, and catalog description for boun-archive."""

    course_id: int | None = None
    term: str
    department: str
    course_code: str
    section: str
    course_name: str
    desc_url: str = ""
    description_link_url: str = ""
    syllabus_url: str = ""
    syllabus_hash: str = ""
    syllabus_content_type: str = ""
    syllabus_text: str = ""
    syllabus_fetched_at: str | None = None
    catalog_en_url: str = ""
    catalog_tr_url: str = ""
    catalog_en_text: str = ""
    catalog_tr_text: str = ""
    catalog_text: str = ""
    catalog_hash: str = ""


class DepartmentDTO(BaseModel):
    """Department DTO."""

    code: str
    name: str
    bolum: str | None = None
    url: str | None = None


class QuotaDTO(BaseModel):
    """Quota capacity DTO."""

    department: str
    status: str
    quota: str
    current: str
    quota_numeric: int | None = None
    current_numeric: int | None = None
    is_consent: bool = False
    is_unlimited: bool = False
    available: int | None = None


class QuotaSnapshotDTO(BaseModel):
    """Persisted point-in-time quota snapshot DTO."""

    id: int | None = None
    term: str
    course_code: str
    section: str
    department: str
    status: str
    quota: str
    current: str
    quota_numeric: int | None = None
    current_numeric: int | None = None
    is_consent: bool = False
    is_unlimited: bool = False
    available: int | None = None
    captured_at: str


class DeltaEventDTO(BaseModel):
    """Course delta event DTO."""

    id: int | None = None
    change_type: ChangeType
    term: str
    department: str
    course_code: str
    section: str
    timestamp: str
    old_value: dict[str, object] | None = None
    new_value: dict[str, object] | None = None
    details: str | None = None


class ScrapeRunDTO(BaseModel):
    """Scrape run status and summary DTO."""

    run_id: str
    term: str
    status: RunStatus
    total_departments: int = 0
    completed_departments: int = 0
    total_courses: int = 0
    total_slots: int = 0
    changes_detected: int = 0
    started_at: str | None = None
    completed_at: str | None = None
    error_message: str | None = None


class CourseFilterParams(BaseModel):
    """Filter parameters for querying courses."""

    term: str | None = None
    department: str | None = None
    course_code: str | None = None
    instructor: str | None = None
    day: str | None = None
    hour: str | None = None
    room: str | None = None
    slot_title: str | None = None
    keyword: str | None = None
    page: int = Field(default=1, ge=1)
    size: int = Field(default=50, ge=1, le=500)


class PaginatedResponse(BaseModel, Generic[T]):
    """Generic paginated envelope for collections."""

    items: list[T]
    total: int
    page: int
    size: int
    pages: int


class QuotaQueryItem(BaseModel):
    """Item for batch quota queries."""

    term: str
    abbr: str
    code: str
    section: str = ""


class BatchQuotaRequest(BaseModel):
    """Payload for batch quota requests."""

    items: list[QuotaQueryItem] = Field(default_factory=list, max_length=200)
    concurrency: int = Field(default=5, ge=1, le=50)
    bypass_cache: bool = False


class ScrapeTriggerRequest(BaseModel):
    """Payload for triggering a scraper cycle."""

    term: str | None = None
    departments: list[str] | None = None
    skip_already_scraped: bool = False
    failed_only: bool = False
    export: bool = True
    dispatch_webhooks: bool = True
    background: bool = True
    all_terms: bool = False
    capture_quota: bool = False


class DepartmentCoverageItemDTO(BaseModel):
    """Per-department scrape status and course count."""

    code: str
    name: str
    term: str
    course_count: int = 0
    last_scraped_at: str | None = None
    status: DepartmentStatus = DepartmentStatus.PENDING
    error_message: str | None = None
    cached_at: str | None = None


class TermCoverageSummaryDTO(BaseModel):
    """Summary of department scrape progress and courses for an academic term."""

    term: str
    total_departments: int = 0
    completed_departments: int = 0
    pending_departments: int = 0
    failed_departments: int = 0
    quarantined_departments: int = 0
    total_courses: int = 0
    percent_complete: float = 0.0
    last_scraped_at: str | None = None
    departments: list[DepartmentCoverageItemDTO] = []


class MasterCoverageSummaryDTO(BaseModel):
    """Aggregate multi-term scrape coverage telemetry and status metrics."""

    total_terms: int = 0
    total_departments: int = 0
    completed_departments: int = 0
    pending_departments: int = 0
    failed_departments: int = 0
    quarantined_departments: int = 0
    total_courses: int = 0
    percent_complete: float = 0.0
    terms: list[TermCoverageSummaryDTO] = []


class ScrapeStatusDTO(BaseModel):
    """Scraper scheduler and engine status."""

    is_running: bool
    is_scraping: bool
    interval_seconds: int
    cron_expression: str | None = None
    default_term: str | None = None
    run_count: int
    last_run_time: str | None = None
    next_run_time: str | None = None
    last_run_summary: dict[str, Any] | None = None
    current_progress: dict[str, Any] | None = None


class ScheduleConfigRequest(BaseModel):
    """Payload for updating scheduler execution timing and target term."""

    interval_seconds: int | None = Field(default=None, ge=60, le=86400 * 30)
    cron_expression: str | None = None
    default_term: str | None = None

    @field_validator("cron_expression")
    @classmethod
    def validate_cron(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        if not trimmed:
            return ""
        if not croniter.croniter.is_valid(trimmed):
            raise ValueError(f"Invalid cron expression: '{trimmed}'")
        return trimmed


class ScheduleConfigDTO(BaseModel):
    """Current scheduler configuration and daemon state."""

    interval_seconds: int
    cron_expression: str | None = None
    default_term: str | None = None
    is_running: bool


class LogEntryDTO(BaseModel):
    """Structured log record for API consumers."""

    timestamp: str
    level: str
    name: str
    message: str


class HealthCheckDTO(BaseModel):
    """Dokploy / Docker health check response."""

    status: str = "ok"
    service: str = "boun-scrape"
    version: str = "0.2.0"


class StatsDTO(BaseModel):
    """Aggregate database statistics and telemetry."""

    total_courses: int
    total_slots: int
    total_departments: int
    total_terms: int
    last_scraped: str | None = None
    last_cached_departments_at: str | None = None


# Conversion helpers
def course_slot_to_dto(slot: CourseSlot) -> CourseSlotDTO:
    """Convert CourseSlot domain model to CourseSlotDTO."""
    return CourseSlotDTO(
        id=slot.id,
        course_id=slot.course_id,
        day=slot.day,
        hour=slot.hour,
        room=slot.room,
        session_type=slot.session_type,
        slot_order=slot.slot_order,
        slot_title=slot.slot_title,
        instructor=slot.instructor,
    )


def course_to_dto(course: Course) -> CourseDTO:
    """Convert Course domain model to CourseDTO."""
    return CourseDTO(
        id=course.id,
        term=course.term,
        department=course.department,
        course_code=course.course_code,
        section=course.section,
        course_name=course.course_name,
        instructor=course.instructor,
        instructors=course.instructors or ([s.strip() for s in course.instructor.split(",") if s.strip()] if course.instructor else []),
        credits=course.credits,
        ects=course.ects,
        delivery_method=course.delivery_method,
        exam_location=course.exam_location,
        exam_date=course.exam_date,
        sl=course.sl,
        required_for=course.required_for,
        departments=course.departments,
        slots=[course_slot_to_dto(s) for s in course.slots],
        raw_code=course.raw_code,
        desc_url=course.desc_url,
        description_link_url=course.description_link_url,
        syllabus_url=course.syllabus_url,
        syllabus_hash=course.syllabus_hash,
        catalog_hash=course.catalog_hash,
        has_syllabus=bool(course.syllabus_url or course.syllabus_hash),
    )


def catalog_to_dto(cat: CatalogDescription) -> CatalogDescriptionDTO:
    """Convert CatalogDescription domain model to CatalogDescriptionDTO."""
    return CatalogDescriptionDTO(
        course_code=cat.course_code,
        display_code=cat.display_code,
        title=cat.title,
        en_url=cat.en_url,
        tr_url=cat.tr_url,
        en_text=cat.en_text,
        tr_text=cat.tr_text,
        canonical_text=cat.canonical_text,
        content_hash=cat.content_hash,
        updated_at=cat.updated_at,
    )


def course_content_to_dto(
    course: Course,
    syllabus: CourseSyllabus | None = None,
    catalog: CatalogDescription | None = None,
) -> CourseContentDTO:
    """Assemble CourseContentDTO combining course links, extracted syllabus, and catalog description."""
    return CourseContentDTO(
        course_id=course.id,
        term=course.term,
        department=course.department,
        course_code=course.course_code,
        section=course.section,
        course_name=course.course_name,
        desc_url=course.desc_url,
        description_link_url=course.description_link_url,
        syllabus_url=course.syllabus_url,
        syllabus_hash=course.syllabus_hash or (syllabus.sha256 if syllabus else ""),
        syllabus_content_type=syllabus.content_type if syllabus else "",
        syllabus_text=syllabus.extracted_text if syllabus else "",
        syllabus_fetched_at=syllabus.fetched_at if syllabus else None,
        catalog_en_url=catalog.en_url if catalog else "",
        catalog_tr_url=catalog.tr_url if catalog else "",
        catalog_en_text=catalog.en_text if catalog else "",
        catalog_tr_text=catalog.tr_text if catalog else "",
        catalog_text=catalog.canonical_text if catalog else "",
        catalog_hash=course.catalog_hash or (catalog.content_hash if catalog else ""),
    )


def department_to_dto(dept: Department) -> DepartmentDTO:
    """Convert Department domain model to DepartmentDTO."""
    return DepartmentDTO(
        code=dept.code,
        name=dept.name,
        bolum=dept.bolum,
        url=dept.url,
    )


def quota_to_dto(q: QuotaRecord) -> QuotaDTO:
    """Convert QuotaRecord domain model to QuotaDTO."""
    return QuotaDTO(
        department=q.department,
        status=q.status,
        quota=q.quota,
        current=q.current,
        quota_numeric=q.quota_numeric,
        current_numeric=q.current_numeric,
        is_consent=q.is_consent,
        is_unlimited=q.is_unlimited,
        available=q.available,
    )


def quota_snapshot_to_dto(s: QuotaSnapshot) -> QuotaSnapshotDTO:
    """Convert QuotaSnapshot domain model to QuotaSnapshotDTO."""
    return QuotaSnapshotDTO(
        id=s.id,
        term=s.term,
        course_code=s.course_code,
        section=s.section,
        department=s.record.department,
        status=s.record.status,
        quota=s.record.quota,
        current=s.record.current,
        quota_numeric=s.record.quota_numeric,
        current_numeric=s.record.current_numeric,
        is_consent=s.record.is_consent,
        is_unlimited=s.record.is_unlimited,
        available=s.record.available,
        captured_at=s.captured_at or "",
    )


def delta_to_dto(d: CourseDeltaEvent) -> DeltaEventDTO:
    """Convert CourseDeltaEvent domain model to DeltaEventDTO."""
    return DeltaEventDTO(
        id=d.id,
        change_type=d.change_type,
        term=d.term,
        department=d.department,
        course_code=d.course_code,
        section=d.section,
        timestamp=d.timestamp,
        old_value=d.old_value,
        new_value=d.new_value,
        details=d.details,
    )


def run_to_dto(r: ScrapeRunSummary) -> ScrapeRunDTO:
    """Convert ScrapeRunSummary domain model to ScrapeRunDTO."""
    return ScrapeRunDTO(
        run_id=r.run_id,
        term=r.term,
        status=r.status,
        total_departments=r.total_departments,
        completed_departments=r.completed_departments,
        total_courses=r.total_courses,
        total_slots=r.total_slots,
        changes_detected=r.changes_detected,
        started_at=r.started_at,
        completed_at=r.completed_at,
        error_message=r.error_message,
    )
