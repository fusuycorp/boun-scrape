"""Delta detection engine for tracking schedule changes across scrape cycles."""

from datetime import datetime, timezone

from boun_scrape.domain.events import ChangeType, CourseDeltaEvent
from boun_scrape.domain.models import (
    Course,
    compute_course_hash,
    course_slot_to_dict,
    course_to_dict,
)

__all__ = [
    "compute_course_hash",
    "compute_deltas",
    "course_slot_to_dict",
    "course_to_dict",
]


_META_DIFF_FIELDS = (
    "course_name",
    "credits",
    "ects",
    "delivery_method",
    "exam_location",
    "exam_date",
    "sl",
    "required_for",
    "departments",
    "desc_url",
)


def _diff_modified_course(
    prev: Course, curr: Course, term: str, timestamp: str
) -> list[CourseDeltaEvent]:
    """Produce granular delta events comparing two modified Course snapshots."""
    prev_dict = course_to_dict(prev)
    curr_dict = course_to_dict(curr)
    events: list[CourseDeltaEvent] = []

    if prev.instructor != curr.instructor:
        events.append(
            CourseDeltaEvent(
                change_type=ChangeType.INSTRUCTOR_CHANGED,
                term=term,
                department=curr.department,
                course_code=curr.course_code,
                section=curr.section,
                timestamp=timestamp,
                old_value={"instructor": prev.instructor},
                new_value={"instructor": curr.instructor},
                details=f"Instructor changed from '{prev.instructor}' to '{curr.instructor}'.",
            )
        )

    prev_rooms = [s["room"] for s in prev_dict["slots"]]
    curr_rooms = [s["room"] for s in curr_dict["slots"]]
    if prev_rooms != curr_rooms:
        events.append(
            CourseDeltaEvent(
                change_type=ChangeType.ROOM_CHANGED,
                term=term,
                department=curr.department,
                course_code=curr.course_code,
                section=curr.section,
                timestamp=timestamp,
                old_value={"rooms": prev_rooms, "slots": prev_dict["slots"]},
                new_value={"rooms": curr_rooms, "slots": curr_dict["slots"]},
                details=f"Rooms changed from {prev_rooms} to {curr_rooms}.",
            )
        )

    prev_schedule_slots = [
        (s["day"], s["hour"], s["session_type"], s["slot_title"])
        for s in prev_dict["slots"]
    ]
    curr_schedule_slots = [
        (s["day"], s["hour"], s["session_type"], s["slot_title"])
        for s in curr_dict["slots"]
    ]
    if prev_schedule_slots != curr_schedule_slots:
        events.append(
            CourseDeltaEvent(
                change_type=ChangeType.SLOTS_CHANGED,
                term=term,
                department=curr.department,
                course_code=curr.course_code,
                section=curr.section,
                timestamp=timestamp,
                old_value={"slots": prev_dict["slots"]},
                new_value={"slots": curr_dict["slots"]},
                details="Course session time slots changed.",
            )
        )

    if prev.syllabus_url != curr.syllabus_url or prev.syllabus_hash != curr.syllabus_hash:
        events.append(
            CourseDeltaEvent(
                change_type=ChangeType.SYLLABUS_CHANGED,
                term=term,
                department=curr.department,
                course_code=curr.course_code,
                section=curr.section,
                timestamp=timestamp,
                old_value={"syllabus_url": prev.syllabus_url, "syllabus_hash": prev.syllabus_hash},
                new_value={"syllabus_url": curr.syllabus_url, "syllabus_hash": curr.syllabus_hash},
                details=f"Course syllabus updated for {curr.full_code}.",
            )
        )

    if prev.description_link_url != curr.description_link_url or prev.catalog_hash != curr.catalog_hash:
        events.append(
            CourseDeltaEvent(
                change_type=ChangeType.DESCRIPTION_CHANGED,
                term=term,
                department=curr.department,
                course_code=curr.course_code,
                section=curr.section,
                timestamp=timestamp,
                old_value={
                    "description_link_url": prev.description_link_url,
                    "catalog_hash": prev.catalog_hash,
                },
                new_value={
                    "description_link_url": curr.description_link_url,
                    "catalog_hash": curr.catalog_hash,
                },
                details=f"Course catalog description updated for {curr.full_code}.",
            )
        )

    meta_diff_fields = [f for f in _META_DIFF_FIELDS if prev_dict[f] != curr_dict[f]]
    if meta_diff_fields or not events:
        events.append(
            CourseDeltaEvent(
                change_type=ChangeType.MODIFIED,
                term=term,
                department=curr.department,
                course_code=curr.course_code,
                section=curr.section,
                timestamp=timestamp,
                old_value={f: prev_dict[f] for f in meta_diff_fields} if meta_diff_fields else prev_dict,
                new_value={f: curr_dict[f] for f in meta_diff_fields} if meta_diff_fields else curr_dict,
                details=(
                    f"Fields changed: {', '.join(meta_diff_fields)}"
                    if meta_diff_fields
                    else f"Course {curr.full_code} modified."
                ),
            )
        )

    return events


def compute_deltas(
    previous_courses: list[Course],
    current_courses: list[Course],
    run_id: str,
    term: str,
    scraped_departments: list[str] | set[str] | None = None,
) -> list[CourseDeltaEvent]:
    """Compare previous and current course lists to produce discrete delta events."""
    timestamp = datetime.now(timezone.utc).isoformat()
    events: list[CourseDeltaEvent] = []

    if scraped_departments is not None:
        dept_set = set(scraped_departments)
        previous_courses = [c for c in previous_courses if c.department in dept_set]
        current_courses = [c for c in current_courses if c.department in dept_set]

    prev_map = {(c.department, c.course_code, c.section): c for c in previous_courses}
    curr_map = {(c.department, c.course_code, c.section): c for c in current_courses}

    for key, curr in curr_map.items():
        if key not in prev_map:
            events.append(
                CourseDeltaEvent(
                    change_type=ChangeType.ADDED,
                    term=term,
                    department=curr.department,
                    course_code=curr.course_code,
                    section=curr.section,
                    timestamp=timestamp,
                    old_value=None,
                    new_value=course_to_dict(curr),
                    details=f"Course {curr.full_code} was added.",
                )
            )
        elif compute_course_hash(prev_map[key]) != compute_course_hash(curr):
            events.extend(_diff_modified_course(prev_map[key], curr, term, timestamp))

    for key, prev in prev_map.items():
        if key not in curr_map:
            events.append(
                CourseDeltaEvent(
                    change_type=ChangeType.REMOVED,
                    term=term,
                    department=prev.department,
                    course_code=prev.course_code,
                    section=prev.section,
                    timestamp=timestamp,
                    old_value=course_to_dict(prev),
                    new_value=None,
                    details=f"Course {prev.full_code} was removed.",
                )
            )

    return events
