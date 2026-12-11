"""Pure domain models and enums for boun-scrape."""

from dataclasses import dataclass, field
from enum import StrEnum
import hashlib
import json
from typing import Any



class DayOfWeek(StrEnum):
    """Standard day representation in Boğaziçi schedule codes."""

    MON = "M"
    TUE = "T"
    WED = "W"
    THU = "Th"
    FRI = "F"
    SAT = "St"
    SUN = "Su"
    TBA = "TBA"


class SessionType(StrEnum):
    """Explicit session kind for a course timeslot."""

    CLASS = "class"
    PS = "ps"
    LAB = "lab"


class QuotaStatus(StrEnum):
    """Course quota availability status."""

    OPEN = "Open"
    CLOSED = "Closed"
    CONSENT = "Consent"
    UNLIMITED = "Unlimited"
    UNKNOWN = "Unknown"


class RunStatus(StrEnum):
    """Execution status for a scraping job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DepartmentStatus(StrEnum):
    """Explicit scrape lifecycle state for a department within a term."""

    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    QUARANTINED = "QUARANTINED"


class SchedulerDaemonState(StrEnum):
    """Explicit lifecycle state for the scheduler background daemon loop."""

    STOPPED = "stopped"
    RUNNING = "running"
    STOPPING = "stopping"


class SchedulerCycleState(StrEnum):
    """Explicit execution state for a single scrape cycle."""

    IDLE = "idle"
    SCRAPING = "scraping"


def compute_run_status(total_departments: int, completed_departments: int) -> RunStatus:
    """Pure transition helper mapping department outcomes to a terminal RunStatus."""
    if total_departments <= 0 or completed_departments >= total_departments:
        return RunStatus.COMPLETED
    if completed_departments <= 0:
        return RunStatus.FAILED
    return RunStatus.PARTIAL


@dataclass(slots=True, kw_only=True)
class Department:
    """Department / Program entity."""

    code: str
    name: str
    bolum: str | None = None
    url: str | None = None


@dataclass(slots=True, kw_only=True)
class CourseSlot:
    """A single timeslot and room allocation for a course session."""

    id: int | None = None
    course_id: int | None = None
    day: str
    hour: str
    room: str
    session_type: SessionType = SessionType.CLASS
    slot_order: int = 0
    slot_title: str | None = None
    instructor: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.session_type, SessionType):
            raw = str(self.session_type or "").strip().lower()
            self.session_type = SessionType(raw) if raw in ("class", "ps", "lab") else SessionType.CLASS
        self.slot_order = int(self.slot_order)


@dataclass(slots=True, kw_only=True)
class Course:
    """A full course entity with session slots."""

    id: int | None = None
    term: str
    department: str
    course_code: str
    section: str
    course_name: str
    instructor: str = ""
    instructors: list[str] = field(default_factory=list)
    credits: float = 0.0
    ects: float = 0.0
    delivery_method: str = ""
    exam_location: str = ""
    exam_date: str = ""
    sl: str = ""
    required_for: str = ""
    departments: str = ""
    slots: list[CourseSlot] = field(default_factory=list)
    raw_code: str | None = None
    desc_url: str = ""
    description_link_url: str = ""
    syllabus_url: str = ""
    syllabus_hash: str = ""
    catalog_hash: str = ""

    def __post_init__(self) -> None:
        if not self.instructors and self.instructor:
            self.instructors = [s.strip() for s in self.instructor.split(",") if s.strip()]
        elif self.instructors and not self.instructor:
            self.instructor = ", ".join(self.instructors)

    @property
    def full_code(self) -> str:
        """Full composite course code including section."""
        if self.section:
            return f"{self.course_code}.{self.section}"
        return self.course_code


@dataclass(slots=True, kw_only=True)
class CourseSyllabus:
    """Extracted syllabus artifact and metadata for a course section."""

    syllabus_url: str
    content_type: str = ""
    byte_size: int = 0
    sha256: str = ""
    etag: str = ""
    last_modified: str = ""
    raw_content: bytes = b""
    extracted_text: str = ""
    fetched_at: str | None = None


@dataclass(slots=True, kw_only=True)
class CatalogDescription:
    """University catalog course description merged across EN/TR sources."""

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


@dataclass(slots=True, kw_only=True)
class QuotaRecord:
    """Live or snapshot quota capacity for a department/course."""

    department: str
    status: str
    quota: str
    current: str
    quota_numeric: int | None = None
    current_numeric: int | None = None
    is_consent: bool = False
    is_unlimited: bool = False
    available: int | None = None


@dataclass(slots=True, kw_only=True)
class ScrapeSnapshot:
    """Point-in-time snapshot of parsed courses for a department."""

    term: str
    department_code: str
    courses: list[Course] = field(default_factory=list)
    snapshot_hash: str | None = None
    scraped_at: str | None = None


@dataclass(slots=True, kw_only=True)
class TermScrapeResult:
    """Result of scraping a single term, including per-department success/failure tracking."""

    courses: list[Course]
    departments: list[Department] = field(default_factory=list)
    succeeded_departments: list[str] = field(default_factory=list)
    failed_departments: list[str] = field(default_factory=list)
    quarantined_departments: list[str] = field(default_factory=list)
    updated_syllabi: list[CourseSyllabus] = field(default_factory=list)
    verified_syllabus_urls: list[str] = field(default_factory=list)
    catalog_descriptions: list[CatalogDescription] = field(default_factory=list)
    verified_catalog_codes: list[str] = field(default_factory=list)
    used_fallback_departments: bool = False
    department_course_counts: dict[tuple[str, str], int] = field(default_factory=dict)


@dataclass(slots=True, kw_only=True)
class QuotaSnapshot:
    """Point-in-time captured quota reading for a course section, persisted per scrape cycle."""

    id: int | None = None
    term: str
    course_code: str
    section: str
    record: QuotaRecord
    captured_at: str | None = None


@dataclass(slots=True, kw_only=True)
class ScrapeRunSummary:
    """Summary of a scrape execution."""

    run_id: str
    term: str
    status: RunStatus = RunStatus.PENDING
    total_departments: int = 0
    completed_departments: int = 0
    total_courses: int = 0
    total_slots: int = 0
    changes_detected: int = 0
    started_at: str | None = None
    completed_at: str | None = None
    error_message: str | None = None


def course_slot_to_dict(slot: CourseSlot) -> dict[str, Any]:
    """Serialize CourseSlot to a deterministic dictionary."""
    session_val = (
        slot.session_type.value
        if isinstance(slot.session_type, SessionType)
        else str(slot.session_type or SessionType.CLASS.value)
    )
    return {
        "day": slot.day,
        "hour": slot.hour,
        "room": slot.room,
        "session_type": session_val,
        "slot_order": int(slot.slot_order),
        "slot_title": slot.slot_title or "",
        "instructor": slot.instructor or "",
    }


_DAY_SORT_ORDER: dict[str, int] = {
    "M": 0,
    "T": 1,
    "W": 2,
    "Th": 3,
    "F": 4,
    "St": 5,
    "Su": 6,
    "TBA": 7,
}

_SESSION_TYPE_SORT_ORDER: dict[str, int] = {
    SessionType.CLASS.value: 0,
    SessionType.PS.value: 1,
    SessionType.LAB.value: 2,
}


def _slot_sort_key(slot: dict[str, Any]) -> tuple[int, str, int, str, int, str, str, str]:
    day = str(slot.get("day") or "")
    hour = str(slot.get("hour") or "")
    hour_num = int(hour) if hour.isdigit() else 999
    session_type = str(slot.get("session_type") or SessionType.CLASS.value)
    return (
        _DAY_SORT_ORDER.get(day, 99),
        day,
        hour_num,
        hour,
        _SESSION_TYPE_SORT_ORDER.get(session_type, 99),
        str(slot.get("slot_title") or ""),
        str(slot.get("room") or ""),
        str(slot.get("instructor") or ""),
    )


def course_to_dict(course: Course) -> dict[str, Any]:
    """Serialize Course entity to a deterministic dictionary for diff and hashing."""
    slots = sorted(
        [course_slot_to_dict(s) for s in course.slots],
        key=_slot_sort_key,
    )
    return {
        "term": course.term,
        "department": course.department,
        "course_code": course.course_code,
        "section": course.section,
        "course_name": course.course_name,
        "instructor": course.instructor,
        "instructors": course.instructors,
        "credits": round(float(course.credits), 2),
        "ects": round(float(course.ects), 2),
        "delivery_method": course.delivery_method,
        "exam_location": course.exam_location,
        "exam_date": course.exam_date,
        "sl": course.sl,
        "required_for": course.required_for,
        "departments": course.departments,
        "desc_url": course.desc_url,
        "description_link_url": course.description_link_url,
        "syllabus_url": course.syllabus_url,
        "syllabus_hash": course.syllabus_hash,
        "catalog_hash": course.catalog_hash,
        "slots": slots,
    }


def compute_course_hash(course: Course) -> str:
    """Compute a deterministic SHA-256 hash for a course and its slots (order-invariant)."""
    data = course_to_dict(course)
    data["slots"] = [
        {k: v for k, v in slot.items() if k != "slot_order"}
        for slot in data["slots"]
    ]
    canonical_json = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

