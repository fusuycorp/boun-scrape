"""High-performance repository for SQLite persistence of courses, slots, and runs."""

from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from typing import Any

from boun_scrape.domain.dto import (
    CourseFilterParams,
    DepartmentCoverageItemDTO,
    MasterCoverageSummaryDTO,
    TermCoverageSummaryDTO,
)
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
    compute_course_hash,
)
from boun_scrape.storage.database import DatabaseManager, format_utc_z, normalize_utc_timestamp


_normalize_timestamp = normalize_utc_timestamp


def _row_to_course(row: sqlite3.Row, slots: list[CourseSlot]) -> Course:
    """Map a database row and slot list to a Course domain entity."""
    keys = set(row.keys())
    return Course(
        id=row["id"],
        term=row["term"],
        department=row["department"],
        course_code=row["course_code"],
        section=row["section"],
        course_name=row["course_name"] or "",
        instructor=row["instructor"] or "",
        credits=float(row["credits"] or 0.0),
        ects=float(row["ects"] or 0.0),
        delivery_method=row["delivery_method"] or "",
        exam_location=row["exam_location"] or "",
        exam_date=row["exam_date"] or "",
        sl=row["sl"] or "",
        required_for=row["required_for"] or "",
        departments=row["departments"] or "",
        desc_url=(row["desc_url"] or "") if "desc_url" in keys else "",
        description_link_url=(row["description_link_url"] or "") if "description_link_url" in keys else "",
        syllabus_url=(row["syllabus_url"] or "") if "syllabus_url" in keys else "",
        syllabus_hash=(row["syllabus_hash"] or "") if "syllabus_hash" in keys else "",
        catalog_hash=(row["catalog_hash"] or "") if "catalog_hash" in keys else "",
        slots=slots,
    )


def _row_to_slot(row: sqlite3.Row) -> CourseSlot:
    """Map a course_slots database row to a CourseSlot domain entity."""
    keys = set(row.keys())
    raw_st = (row["session_type"] or "class") if "session_type" in keys else "class"
    try:
        session_type = SessionType(str(raw_st).strip().lower())
    except ValueError:
        session_type = SessionType.CLASS
    slot_order = int(row["slot_order"] or 0) if "slot_order" in keys else 0
    return CourseSlot(
        id=row["id"],
        course_id=row["course_id"],
        day=row["day"] or "",
        hour=row["hour"] or "",
        room=row["room"] or "",
        session_type=session_type,
        slot_order=slot_order,
        slot_title=row["slot_title"],
        instructor=row["instructor"],
    )


def _merge_duplicate_courses(courses: list[Course]) -> list[Course]:
    """Deduplicate incoming courses by section key while merging slots and instructors."""
    merged: list[Course] = []
    seen: dict[tuple[str, str, str, str], Course] = {}
    for course in courses:
        key = (course.term, course.department, course.course_code, course.section)
        if key not in seen:
            seen[key] = course
            merged.append(course)
            continue
        existing = seen[key]
        offset = len(existing.slots)
        for idx, slot in enumerate(course.slots):
            slot.slot_order = offset + idx
            existing.slots.append(slot)
        if not course.instructor:
            continue
        existing_list = [s.strip() for s in (existing.instructor or "").split(",") if s.strip()]
        if course.instructor.strip() not in existing_list:
            existing_list.append(course.instructor.strip())
            existing.instructor = ", ".join(existing_list)
            existing.instructors = list(existing_list)
    return merged


def _build_course_filters(filters: CourseFilterParams) -> tuple[str, list[Any]]:
    """Build parameterized WHERE clause and bind values from CourseFilterParams."""
    conditions: list[str] = []
    params: list[Any] = []
    if filters.term:
        conditions.append("c.term = ?")
        params.append(filters.term)
    if filters.department:
        conditions.append("c.department = ?")
        params.append(filters.department.upper())
    if filters.course_code:
        conditions.append("(c.course_code LIKE ? OR c.course_code = ?)")
        params.extend([f"%{filters.course_code}%", filters.course_code])
    if filters.instructor:
        conditions.append("c.instructor LIKE ?")
        params.append(f"%{filters.instructor}%")
    slot_filters = (
        (filters.day, "s.day = ?", filters.day),
        (filters.hour, "s.hour LIKE ?", f"%{filters.hour}%" if filters.hour else None),
        (filters.room, "s.room LIKE ?", f"%{filters.room}%" if filters.room else None),
        (filters.slot_title, "s.slot_title LIKE ?", f"%{filters.slot_title}%" if filters.slot_title else None),
    )
    for raw_val, expr, bound_val in slot_filters:
        if raw_val:
            conditions.append(f"EXISTS (SELECT 1 FROM course_slots s WHERE s.course_id = c.id AND {expr})")
            params.append(bound_val)
    if filters.keyword:
        conditions.append(
            "(c.course_code LIKE ? OR c.course_name LIKE ? OR c.instructor LIKE ? OR c.department LIKE ?)"
        )
        kw = f"%{filters.keyword}%"
        params.extend([kw, kw, kw, kw])
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return where_clause, params


def _row_to_delta_event(row: sqlite3.Row) -> CourseDeltaEvent:
    """Convert a course_deltas database row into a CourseDeltaEvent entity."""
    try:
        ctype = ChangeType(row["change_type"])
    except (ValueError, TypeError):
        ctype = ChangeType.MODIFIED

    old_val = json.loads(row["previous_data"]) if row["previous_data"] else None
    new_val = json.loads(row["current_data"]) if row["current_data"] else None

    dept = ""
    if "department" in row.keys() and row["department"]:
        dept = str(row["department"])
    elif isinstance(new_val, dict) and new_val.get("department"):
        dept = str(new_val["department"])
    elif isinstance(old_val, dict) and old_val.get("department"):
        dept = str(old_val["department"])
    elif row["course_code"]:
        dept = str(row["course_code"]).strip().split()[0]

    return CourseDeltaEvent(
        id=row["id"] if "id" in row.keys() else None,
        change_type=ctype,
        term=row["term"],
        department=dept,
        course_code=row["course_code"],
        section=row["section"],
        timestamp=row["created_at"],
        old_value=old_val,
        new_value=new_val,
        details=f"{ctype.value} on {row['course_code']}.{row['section']}",
    )


class CourseRepository:
    """Repository managing domain persistence, indexing, and queries."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def _conn_save_departments(
        self,
        conn: sqlite3.Connection,
        term: str,
        depts: list[Department],
        *,
        discovery_source: str = "live",
        replace_fallback: bool = False,
    ) -> None:
        if not depts:
            return
        rows = [
            (d.code, d.name, term, (d.bolum or d.url or "").strip(), discovery_source)
            for d in depts
        ]
        conn.executemany(
            """
            INSERT INTO departments (code, name, term, url_bolum, discovery_source, cached_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(code, term, url_bolum) DO UPDATE SET
                name = excluded.name,
                discovery_source = CASE
                    WHEN excluded.discovery_source = 'live' THEN 'live'
                    ELSE departments.discovery_source
                END,
                cached_at = CURRENT_TIMESTAMP
            """,
            rows,
        )
        if replace_fallback and discovery_source == "live":
            live_keys = {(r[0], r[3]) for r in rows}
            stale_fallback = conn.execute(
                "SELECT code, url_bolum FROM departments WHERE term = ? AND discovery_source = 'fallback'",
                (term,),
            ).fetchall()
            for r in stale_fallback:
                if (r["code"], r["url_bolum"]) not in live_keys:
                    conn.execute(
                        "DELETE FROM departments WHERE term = ? AND code = ? AND url_bolum = ? AND discovery_source = 'fallback'",
                        (term, r["code"], r["url_bolum"]),
                    )

    def save_departments(
        self, term: str, depts: list[Department], *, discovery_source: str = "live"
    ) -> None:
        """Upsert departments for a specific academic term."""
        if not depts:
            return
        with self.db.transaction() as conn:
            self._conn_save_departments(conn, term, depts, discovery_source=discovery_source)

    def _upsert_course_row(self, conn: sqlite3.Connection, course: Course) -> int | None:
        """Insert or update a course row, populate course.id, and replace its slots."""
        content_hash = compute_course_hash(course)
        row = conn.execute(
            """
            INSERT INTO courses (
                term, department, course_code, section, course_name,
                instructor, credits, ects, delivery_method, exam_location,
                exam_date, sl, required_for, departments,
                desc_url, description_link_url, syllabus_url, syllabus_hash, catalog_hash,
                content_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(term, department, course_code, section) DO UPDATE SET
                course_name = excluded.course_name,
                instructor = excluded.instructor,
                credits = excluded.credits,
                ects = excluded.ects,
                delivery_method = excluded.delivery_method,
                exam_location = excluded.exam_location,
                exam_date = excluded.exam_date,
                sl = excluded.sl,
                required_for = excluded.required_for,
                departments = excluded.departments,
                desc_url = excluded.desc_url,
                description_link_url = excluded.description_link_url,
                syllabus_url = excluded.syllabus_url,
                syllabus_hash = excluded.syllabus_hash,
                catalog_hash = excluded.catalog_hash,
                content_hash = excluded.content_hash,
                updated_at = CURRENT_TIMESTAMP
            RETURNING id
            """,
            (
                course.term,
                course.department,
                course.course_code,
                course.section,
                course.course_name,
                course.instructor,
                course.credits,
                course.ects,
                course.delivery_method,
                course.exam_location,
                course.exam_date,
                course.sl,
                course.required_for,
                course.departments,
                course.desc_url,
                course.description_link_url,
                course.syllabus_url,
                course.syllabus_hash,
                course.catalog_hash,
                content_hash,
            ),
        ).fetchone()
        course_id = row["id"] if row else None
        if not course_id:
            fallback_row = conn.execute(
                "SELECT id FROM courses WHERE term = ? AND department = ? AND course_code = ? AND section = ?",
                (course.term, course.department, course.course_code, course.section),
            ).fetchone()
            course_id = fallback_row["id"] if fallback_row else None

        if course_id is None:
            return None
        course.id = int(course_id)
        conn.execute("DELETE FROM course_slots WHERE course_id = ?", (course_id,))
        if course.slots:
            conn.executemany(
                """
                INSERT INTO course_slots (course_id, day, hour, room, session_type, slot_order, slot_title, instructor)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        course_id,
                        s.day,
                        s.hour,
                        s.room,
                        s.session_type.value if isinstance(s.session_type, SessionType) else str(s.session_type),
                        int(s.slot_order),
                        s.slot_title,
                        s.instructor,
                    )
                    for s in course.slots
                ],
            )
        return int(course_id)

    def _prune_stale_department_courses(
        self,
        conn: sqlite3.Connection,
        term: str,
        merged_courses: list[Course],
        filtered_scraped: list[str] | None,
    ) -> None:
        """Delete stale courses in active terms strictly within scraped departments."""
        if filtered_scraped is None:
            depts_to_prune = [
                r["department"]
                for r in conn.execute(
                    "SELECT DISTINCT department FROM courses WHERE term = ?", (term,)
                ).fetchall()
            ]
        else:
            depts_to_prune = filtered_scraped

        if not depts_to_prune:
            return

        scraped_keys_by_dept: dict[str, set[tuple[str, str]]] = {}
        for c in merged_courses:
            scraped_keys_by_dept.setdefault(c.department, set()).add((c.course_code, c.section))

        to_delete_ids: list[int] = []
        for dept_code in depts_to_prune:
            current_keys = scraped_keys_by_dept.get(dept_code, set())
            dept_rows = conn.execute(
                "SELECT id, course_code, section FROM courses WHERE term = ? AND department = ?",
                (term, dept_code),
            ).fetchall()
            to_delete_ids.extend(
                r["id"] for r in dept_rows if (r["course_code"], r["section"]) not in current_keys
            )

        for i in range(0, len(to_delete_ids), 900):
            chunk = to_delete_ids[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            conn.execute(f"DELETE FROM course_slots WHERE course_id IN ({ph})", chunk)
            conn.execute(f"DELETE FROM courses WHERE id IN ({ph})", chunk)

    def _conn_save_courses_and_slots(
        self,
        conn: sqlite3.Connection,
        term: str,
        courses: list[Course],
        scraped_departments: list[str] | None = None,
        is_active: bool | None = None,
        dept_bolum_counts: dict[tuple[str, str], int] | None = None,
    ) -> int:
        if is_active is None:
            is_active = self.is_active_term(term)

        filtered_scraped: list[str] | None = None
        if scraped_departments is not None:
            filtered_scraped = [
                d for d in dict.fromkeys(s.strip() for s in scraped_departments if s and s.strip()) if d
            ]

        merged_courses = _merge_duplicate_courses(courses)
        for course in merged_courses:
            self._upsert_course_row(conn, course)

        if is_active:
            self._prune_stale_department_courses(conn, term, merged_courses, filtered_scraped)

        depts_to_update = (
            set(filtered_scraped)
            if filtered_scraped is not None
            else {c.department for c in merged_courses}
        )
        dept_counts: dict[str, int] = {}
        for c in merged_courses:
            dept_counts[c.department] = dept_counts.get(c.department, 0) + 1

        updated_by_bolum: set[str] = set()
        if dept_bolum_counts:
            for (dept_code, url_bolum), count in dept_bolum_counts.items():
                if dept_code in depts_to_update:
                    self._conn_update_department_scrape_status(
                        conn,
                        term=term,
                        code=dept_code,
                        course_count=count,
                        status=DepartmentStatus.COMPLETED,
                        error=None,
                        url_bolum=url_bolum,
                    )
                    updated_by_bolum.add(dept_code)

        for dept_code in depts_to_update - updated_by_bolum:
            self._conn_update_department_scrape_status(
                conn,
                term=term,
                code=dept_code,
                course_count=dept_counts.get(dept_code, 0),
                status=DepartmentStatus.COMPLETED,
                error=None,
            )
        return len(merged_courses)

    def save_courses_and_slots(
        self,
        term: str,
        courses: list[Course],
        scraped_departments: list[str] | None = None,
        is_active: bool | None = None,
    ) -> int:
        """Atomically persist courses and slots for a given term.

        For past terms (is_active=False), existing courses and slots are never deleted,
        protecting historical catalog data from transient empty scrapes or changes.
        For active terms (is_active=True), upstream is the source of truth, so rows for
        scraped_departments are replaced. If scraped_departments is provided, only rows
        for those departments are replaced -- departments not in this list are left
        untouched. Pass None (the default) to replace all departments for the term.

        Returns the total number of courses persisted.
        """
        with self.db.transaction() as conn:
            return self._conn_save_courses_and_slots(
                conn,
                term=term,
                courses=courses,
                scraped_departments=scraped_departments,
                is_active=is_active,
            )

    def get_courses(self, filters: CourseFilterParams) -> tuple[list[Course], int]:
        """Query courses with pagination, filters, and eager slot fetching."""
        where_clause, params = _build_course_filters(filters)

        with self.db.connection() as conn:
            count_query = f"SELECT COUNT(*) AS total FROM courses c {where_clause}"
            total = conn.execute(count_query, params).fetchone()["total"]
            if total == 0:
                return [], 0

            offset = (filters.page - 1) * filters.size
            course_query = f"""
                SELECT c.*
                FROM courses c
                {where_clause}
                ORDER BY c.course_code ASC, c.section ASC, c.id ASC
                LIMIT ? OFFSET ?
            """
            course_rows = conn.execute(course_query, (*params, filters.size, offset)).fetchall()

            course_ids = [row["id"] for row in course_rows]
            slots_by_course_id: dict[int, list[CourseSlot]] = {cid: [] for cid in course_ids}

            if course_ids:
                placeholders = ",".join("?" * len(course_ids))
                slots_query = f"""
                    SELECT *
                    FROM course_slots
                    WHERE course_id IN ({placeholders})
                    ORDER BY course_id, slot_order ASC, id ASC
                """
                slot_rows = conn.execute(slots_query, course_ids).fetchall()
                for slot_row in slot_rows:
                    cid = slot_row["course_id"]
                    slots_by_course_id[cid].append(_row_to_slot(slot_row))

            courses = [
                _row_to_course(row, slots_by_course_id[row["id"]])
                for row in course_rows
            ]
            return courses, total

    def get_courses_by_term(self, term: str) -> list[Course]:
        """Fetch all courses and their slots for a given term without pagination limits."""
        with self.db.connection() as conn:
            course_rows = conn.execute(
                """
                SELECT * FROM courses
                WHERE term = ?
                ORDER BY course_code ASC, section ASC, id ASC
                """,
                (term,),
            ).fetchall()
            if not course_rows:
                return []

            slots_by_course_id: dict[int, list[CourseSlot]] = {row["id"]: [] for row in course_rows}
            slots_query = """
                SELECT s.* FROM course_slots s
                JOIN courses c ON s.course_id = c.id
                WHERE c.term = ?
                ORDER BY s.course_id, s.slot_order ASC, s.id ASC
            """
            slot_rows = conn.execute(slots_query, (term,)).fetchall()
            for slot_row in slot_rows:
                cid = slot_row["course_id"]
                if cid in slots_by_course_id:
                    slots_by_course_id[cid].append(_row_to_slot(slot_row))

            return [
                _row_to_course(row, slots_by_course_id[row["id"]])
                for row in course_rows
            ]

    def get_course_by_id(self, course_id: int) -> Course | None:
        """Fetch a single course with its slots by course primary key ID."""
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM courses WHERE id = ?", (course_id,)
            ).fetchone()
            if row is None:
                return None

            slot_rows = conn.execute(
                "SELECT * FROM course_slots WHERE course_id = ? ORDER BY slot_order ASC, id ASC",
                (course_id,),
            ).fetchall()
            slots = [_row_to_slot(s) for s in slot_rows]
            return _row_to_course(row, slots)

    def get_departments(self, term: str | None = None, *, live_only: bool = False) -> list[Department]:
        """Fetch departments, optionally filtered by term and live discovery source."""
        with self.db.connection() as conn:
            source_clause = " AND discovery_source = 'live'" if live_only else ""
            if term:
                rows = conn.execute(
                    f"SELECT code, name, term, url_bolum FROM departments WHERE term = ?{source_clause} ORDER BY code ASC, url_bolum ASC",
                    (term,),
                ).fetchall()
            else:
                where_clause = "WHERE discovery_source = 'live'" if live_only else ""
                rows = conn.execute(
                    f"SELECT DISTINCT code, name, url_bolum FROM departments {where_clause} ORDER BY code ASC, url_bolum ASC"
                ).fetchall()

            return [
                Department(
                    code=r["code"],
                    name=r["name"],
                    bolum=r["url_bolum"] or None,
                )
                for r in rows
            ]

    def get_departments_last_cached_at(self, term: str | None = None) -> str | None:
        """Fetch the latest cached_at timestamp for departments, optionally filtered by term."""
        with self.db.connection() as conn:
            if term:
                row = conn.execute(
                    "SELECT MAX(cached_at) AS last_cached FROM departments WHERE term = ?",
                    (term,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT MAX(cached_at) AS last_cached FROM departments"
                ).fetchone()
            return row["last_cached"] if row and row["last_cached"] else None

    def get_terms(self) -> list[str]:
        """Fetch all unique terms present in courses or departments."""
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT term FROM courses
                UNION
                SELECT DISTINCT term FROM departments
                ORDER BY term DESC
                """
            ).fetchall()
            return [r["term"] for r in rows if r["term"]]

    def get_terms_with_scheduled_offerings(self) -> set[str]:
        """Return terms that have at least one course slot with non-empty day and hour."""
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT c.term
                FROM courses c
                JOIN course_slots s ON s.course_id = c.id
                WHERE c.term IS NOT NULL AND c.term != ''
                  AND s.day IS NOT NULL AND s.day != ''
                  AND s.hour IS NOT NULL AND s.hour != ''
                """
            ).fetchall()
            return {r["term"] for r in rows if r["term"]}

    def is_active_term(self, term: str) -> bool:
        """Check if a term is the current active/latest term.

        Past terms are historical archives and must never have existing courses deleted.
        A term is considered active if it matches or exceeds the latest recorded term in the
        database, or if no terms are recorded yet.
        """
        terms = self.get_terms()
        if not terms:
            return True
        return term >= terms[0]

    def save_scrape_run(self, summary: ScrapeRunSummary) -> None:
        """Persist or update scrape run execution status."""
        status_val = (
            summary.status.value
            if isinstance(summary.status, RunStatus)
            else str(summary.status)
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO scrape_runs (
                    run_id, term, started_at, completed_at,
                    total_departments, completed_departments, total_courses, total_slots,
                    changes_detected, status, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    term = excluded.term,
                    started_at = excluded.started_at,
                    completed_at = excluded.completed_at,
                    total_departments = excluded.total_departments,
                    completed_departments = excluded.completed_departments,
                    total_courses = excluded.total_courses,
                    total_slots = excluded.total_slots,
                    changes_detected = excluded.changes_detected,
                    status = excluded.status,
                    error_message = excluded.error_message
                """,
                (
                    summary.run_id,
                    summary.term,
                    summary.started_at,
                    summary.completed_at,
                    summary.total_departments,
                    summary.completed_departments,
                    summary.total_courses,
                    summary.total_slots,
                    summary.changes_detected,
                    status_val,
                    summary.error_message,
                ),
            )

    def get_scrape_runs(
        self, term: str | None = None, limit: int = 50
    ) -> list[ScrapeRunSummary]:
        """Fetch recent scrape run summaries."""
        with self.db.connection() as conn:
            if term:
                rows = conn.execute(
                    """
                    SELECT * FROM scrape_runs
                    WHERE term = ?
                    ORDER BY started_at DESC
                    LIMIT ?
                    """,
                    (term, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM scrape_runs
                    ORDER BY started_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

            runs: list[ScrapeRunSummary] = []
            for r in rows:
                try:
                    status = RunStatus(r["status"])
                except (ValueError, TypeError):
                    status = RunStatus.PENDING

                runs.append(
                    ScrapeRunSummary(
                        run_id=r["run_id"],
                        term=r["term"],
                        status=status,
                        total_departments=r["total_departments"] or 0,
                        completed_departments=r["completed_departments"] or 0,
                        total_courses=r["total_courses"] or 0,
                        total_slots=r["total_slots"] or 0,
                        changes_detected=r["changes_detected"] or 0,
                        started_at=r["started_at"],
                        completed_at=r["completed_at"],
                        error_message=r["error_message"],
                    )
                )
            return runs

    def get_latest_run(self, term: str | None = None) -> ScrapeRunSummary | None:
        """Fetch the most recent scrape run summary."""
        runs = self.get_scrape_runs(term=term, limit=1)
        return runs[0] if runs else None

    def _conn_save_deltas(
        self,
        conn: sqlite3.Connection,
        deltas: list[CourseDeltaEvent],
        run_id: str | None = None,
    ) -> None:
        if not deltas:
            return
        rows_to_insert: list[tuple[Any, ...]] = []
        for d in deltas:
            change_type_str = (
                d.change_type.value if isinstance(d.change_type, ChangeType) else str(d.change_type)
            )
            diff_fields = None
            if d.new_value and d.old_value:
                diff_fields = json.dumps(
                    [k for k in d.new_value if d.new_value.get(k) != d.old_value.get(k)]
                )
            elif d.new_value or d.old_value:
                src_dict = d.new_value or d.old_value or {}
                diff_fields = json.dumps(list(src_dict.keys()))

            dept = (d.department or "").strip()
            if not dept and d.course_code:
                dept = d.course_code.strip().split()[0]

            rows_to_insert.append(
                (
                    run_id,
                    d.term,
                    dept,
                    change_type_str,
                    d.course_code,
                    d.section,
                    diff_fields,
                    json.dumps(d.old_value) if d.old_value else None,
                    json.dumps(d.new_value) if d.new_value else None,
                    _normalize_timestamp(d.timestamp) or format_utc_z(),
                )
            )
        conn.executemany(
            """
            INSERT INTO course_deltas (
                run_id, term, department, change_type, course_code, section,
                diff_fields, previous_data, current_data, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )

    def save_deltas(
        self, deltas: list[CourseDeltaEvent], run_id: str | None = None
    ) -> None:
        """Persist course change delta events."""
        if not deltas:
            return
        with self.db.transaction() as conn:
            self._conn_save_deltas(conn, deltas, run_id=run_id)

    def get_deltas(
        self,
        term: str | None = None,
        department: str | None = None,
        run_id: str | None = None,
        after_timestamp: str | None = None,
        after_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
        order: str = "desc",
        limit: int = 100,
    ) -> list[CourseDeltaEvent]:
        """Fetch historical course delta events with optional filtering and keyset pagination."""
        conditions: list[str] = []
        params: list[Any] = []

        for col, val in (("term", term), ("department", department), ("run_id", run_id)):
            if val:
                conditions.append(f"{col} = ?")
                params.append(val)

        after_norm = _normalize_timestamp(after_timestamp)
        since_norm = _normalize_timestamp(since)
        until_norm = _normalize_timestamp(until)
        if after_norm:
            if after_id is not None:
                conditions.append("(created_at, id) > (?, ?)")
                params.extend([after_norm, after_id])
            else:
                conditions.append("created_at > ?")
                params.append(after_norm)
        elif since_norm:
            conditions.append("created_at >= ?")
            params.append(since_norm)
        if until_norm:
            conditions.append("created_at <= ?")
            params.append(until_norm)

        order_dir = "ASC" if str(order).strip().upper() == "ASC" else "DESC"
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        query = f"""
            SELECT * FROM course_deltas
            {where_clause}
            ORDER BY created_at {order_dir}, id {order_dir}
            LIMIT ?
        """
        params.append(limit)

        with self.db.connection() as conn:
            rows = conn.execute(query, params).fetchall()
            events = []
            for r in rows:
                ev = _row_to_delta_event(r)
                ev.details = r["diff_fields"]
                events.append(ev)
            return events

    def save_quota_snapshots_bulk(
        self, rows: list[tuple[str, str, str, QuotaRecord]]
    ) -> None:
        """Persist many quota records across course sections in a single transaction.

        Args:
            rows: list of (term, course_code, section, QuotaRecord) tuples. This is the
                hot path for capture_quota — batching avoids one commit per section.
        """
        if not rows:
            return

        now_utc = format_utc_z()
        with self.db.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO quota_snapshots (
                    term, course_code, section, quota_department, status, quota, current,
                    quota_numeric, current_numeric, is_consent, is_unlimited, available,
                    captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        term, course_code, section, r.department, r.status, r.quota, r.current,
                        r.quota_numeric, r.current_numeric, int(r.is_consent), int(r.is_unlimited),
                        r.available, now_utc,
                    )
                    for term, course_code, section, r in rows
                ],
            )

    def save_quota_snapshots(
        self, term: str, course_code: str, section: str, records: list[QuotaRecord]
    ) -> None:
        """Persist a batch of quota records captured for one course section."""
        if not records:
            return

        now_utc = format_utc_z()
        with self.db.transaction() as conn:
            for r in records:
                conn.execute(
                    """
                    INSERT INTO quota_snapshots (
                        term, course_code, section, quota_department, status, quota, current,
                        quota_numeric, current_numeric, is_consent, is_unlimited, available,
                        captured_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        term, course_code, section, r.department, r.status, r.quota, r.current,
                        r.quota_numeric, r.current_numeric, int(r.is_consent), int(r.is_unlimited),
                        r.available, now_utc,
                    ),
                )

    def prune_quota_snapshots(self, days: int = 30) -> int:
        """Prune quota snapshots older than specified days. Returns number of rows deleted."""
        if days <= 0:
            return 0
        cutoff = format_utc_z(datetime.now(timezone.utc) - timedelta(days=days))
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM quota_snapshots WHERE captured_at < ?",
                (cutoff,),
            )
            return cursor.rowcount

    def _find_expired_run_ids(self, conn: sqlite3.Connection, cutoff_iso: str) -> list[str]:
        """Find non-running scrape run IDs whose completion/start timestamp precedes cutoff_iso."""
        rows = conn.execute(
            "SELECT run_id, completed_at, started_at FROM scrape_runs WHERE status != ?",
            (RunStatus.RUNNING.value,),
        ).fetchall()
        expired: list[str] = []
        for row in rows:
            raw_ts = row["completed_at"] or row["started_at"]
            norm = normalize_utc_timestamp(raw_ts)
            if norm and len(norm) == 27 and norm.endswith("Z") and norm < cutoff_iso:
                expired.append(row["run_id"])
        return expired

    def prune_stale_data(
        self,
        *,
        quota_days: int = 30,
        delta_days: int = 90,
        run_days: int = 90,
        prune_orphan_syllabi: bool = True,
    ) -> dict[str, int]:
        """Prune expired quota snapshots, deltas, scrape runs, and unreferenced syllabi."""
        now_utc = datetime.now(timezone.utc)
        deleted = {
            "quota_snapshots": 0,
            "course_deltas": 0,
            "scrape_runs": 0,
            "orphan_syllabi": 0,
        }
        with self.db.transaction() as conn:
            if quota_days > 0:
                cutoff_q = format_utc_z(now_utc - timedelta(days=quota_days))
                deleted["quota_snapshots"] = conn.execute(
                    "DELETE FROM quota_snapshots WHERE captured_at < ?",
                    (cutoff_q,),
                ).rowcount
            if delta_days > 0:
                cutoff_d = format_utc_z(now_utc - timedelta(days=delta_days))
                deleted["course_deltas"] = conn.execute(
                    "DELETE FROM course_deltas WHERE created_at < ?",
                    (cutoff_d,),
                ).rowcount
            if run_days > 0:
                cutoff_r = format_utc_z(now_utc - timedelta(days=run_days))
                expired_ids = self._find_expired_run_ids(conn, cutoff_r)
                for i in range(0, len(expired_ids), 500):
                    chunk = expired_ids[i : i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    deleted["scrape_runs"] += conn.execute(
                        f"DELETE FROM scrape_runs WHERE run_id IN ({placeholders})",
                        chunk,
                    ).rowcount
            if prune_orphan_syllabi:
                deleted["orphan_syllabi"] = conn.execute(
                    """
                    DELETE FROM course_syllabi
                    WHERE syllabus_url NOT IN (
                        SELECT DISTINCT syllabus_url FROM courses
                        WHERE syllabus_url IS NOT NULL AND syllabus_url != ''
                    )
                    """
                ).rowcount
        return deleted

    def get_quota_snapshots(
        self,
        term: str | None = None,
        after_timestamp: str | None = None,
        after_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
        order: str = "asc",
        limit: int = 500,
    ) -> list[QuotaSnapshot]:
        """Fetch quota snapshots with optional term filtering and keyset pagination."""
        conditions: list[str] = []
        params: list[Any] = []

        if term:
            conditions.append("term = ?")
            params.append(term)

        after_norm = _normalize_timestamp(after_timestamp)
        since_norm = _normalize_timestamp(since)
        until_norm = _normalize_timestamp(until)

        if after_norm:
            if after_id is not None:
                conditions.append("(captured_at, id) > (?, ?)")
                params.extend([after_norm, after_id])
            else:
                conditions.append("captured_at > ?")
                params.append(after_norm)
        elif since_norm:
            conditions.append("captured_at >= ?")
            params.append(since_norm)

        if until_norm:
            conditions.append("captured_at <= ?")
            params.append(until_norm)

        order_dir = "DESC" if str(order).strip().upper() == "DESC" else "ASC"
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        query = f"""
            SELECT * FROM quota_snapshots
            {where_clause}
            ORDER BY captured_at {order_dir}, id {order_dir}
            LIMIT ?
        """
        params.append(limit)

        with self.db.connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [
                QuotaSnapshot(
                    id=row["id"] if "id" in row.keys() else None,
                    term=row["term"],
                    course_code=row["course_code"],
                    section=row["section"],
                    record=QuotaRecord(
                        department=row["quota_department"] or "",
                        status=row["status"] or "",
                        quota=row["quota"] or "",
                        current=row["current"] or "",
                        quota_numeric=row["quota_numeric"],
                        current_numeric=row["current_numeric"],
                        is_consent=bool(row["is_consent"]),
                        is_unlimited=bool(row["is_unlimited"]),
                        available=row["available"],
                    ),
                    captured_at=row["captured_at"],
                )
                for row in rows
            ]

    def _conn_update_department_scrape_status(
        self,
        conn: sqlite3.Connection,
        term: str,
        code: str,
        course_count: int | None = None,
        status: DepartmentStatus | str = DepartmentStatus.COMPLETED,
        error: str | None = None,
        *,
        url_bolum: str | None = None,
    ) -> None:
        status_str = status.value if isinstance(status, DepartmentStatus) else DepartmentStatus(str(status)).value
        bolum_clause = " AND url_bolum = ?" if url_bolum is not None else ""
        bolum_params = (url_bolum,) if url_bolum is not None else ()
        if course_count is not None:
            conn.execute(
                f"""
                UPDATE departments
                SET last_scraped_at = CURRENT_TIMESTAMP,
                    course_count = ?,
                    last_status = ?,
                    last_error = ?
                WHERE term = ? AND code = ?{bolum_clause}
                """,
                (course_count, status_str, error, term, code, *bolum_params),
            )
        else:
            conn.execute(
                f"""
                UPDATE departments
                SET last_scraped_at = CURRENT_TIMESTAMP,
                    last_status = ?,
                    last_error = ?
                WHERE term = ? AND code = ?{bolum_clause}
                """,
                (status_str, error, term, code, *bolum_params),
            )

    def update_department_scrape_status(
        self,
        term: str,
        code: str,
        course_count: int | None = None,
        status: DepartmentStatus | str = DepartmentStatus.COMPLETED,
        error: str | None = None,
        *,
        url_bolum: str | None = None,
    ) -> None:
        """Update the scrape outcome and timestamp for a single department."""
        with self.db.transaction() as conn:
            self._conn_update_department_scrape_status(
                conn,
                term=term,
                code=code,
                course_count=course_count,
                status=status,
                error=error,
                url_bolum=url_bolum,
            )

    def get_completed_department_codes(self, term: str) -> set[str]:
        """Return department codes where all url_bolum entries have COMPLETED status for a term."""
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT code
                FROM departments
                WHERE term = ?
                GROUP BY code
                HAVING COUNT(*) > 0
                   AND SUM(CASE WHEN last_status != ? THEN 1 ELSE 0 END) = 0
                """,
                (term, DepartmentStatus.COMPLETED.value),
            ).fetchall()
            return {row["code"] for row in rows}

    def get_failed_department_codes(self, term: str) -> list[str]:
        """Return distinct department codes in FAILED or QUARANTINED state for a term."""
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT code FROM departments WHERE term = ? AND last_status IN (?, ?) ORDER BY code ASC",
                (term, DepartmentStatus.FAILED.value, DepartmentStatus.QUARANTINED.value),
            ).fetchall()
            return [row["code"] for row in rows]

    def get_term_coverage(self, term: str) -> TermCoverageSummaryDTO:
        """Calculate and return coverage metrics and department breakdown for an academic term."""
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT code, name, term, course_count, last_scraped_at, last_status, last_error, cached_at
                FROM departments
                WHERE term = ?
                ORDER BY code ASC
                """,
                (term,),
            ).fetchall()

            dept_items: list[DepartmentCoverageItemDTO] = []
            for row in rows:
                try:
                    dept_status = DepartmentStatus(row["last_status"] or DepartmentStatus.PENDING.value)
                except ValueError:
                    dept_status = DepartmentStatus.PENDING
                dept_items.append(
                    DepartmentCoverageItemDTO(
                        code=row["code"],
                        name=row["name"],
                        term=row["term"],
                        course_count=row["course_count"] or 0,
                        last_scraped_at=row["last_scraped_at"],
                        status=dept_status,
                        error_message=row["last_error"],
                        cached_at=row["cached_at"],
                    )
                )

            total_depts = len(dept_items)
            completed = sum(1 for d in dept_items if d.status == DepartmentStatus.COMPLETED)
            quarantined = sum(1 for d in dept_items if d.status == DepartmentStatus.QUARANTINED)
            failed = sum(
                1 for d in dept_items if d.status in (DepartmentStatus.FAILED, DepartmentStatus.QUARANTINED)
            )
            pending = total_depts - completed - failed
            total_courses = sum(d.course_count for d in dept_items)
            pct = round((completed / total_depts * 100), 1) if total_depts > 0 else 0.0

            scraped_times = [d.last_scraped_at for d in dept_items if d.last_scraped_at]
            last_scraped = max(scraped_times) if scraped_times else None

            return TermCoverageSummaryDTO(
                term=term,
                total_departments=total_depts,
                completed_departments=completed,
                pending_departments=pending,
                failed_departments=failed,
                quarantined_departments=quarantined,
                total_courses=total_courses,
                percent_complete=pct,
                last_scraped_at=last_scraped,
                departments=dept_items,
            )

    def get_master_coverage(self) -> MasterCoverageSummaryDTO:
        """Calculate aggregate multi-term coverage telemetry across all academic terms."""
        terms = self.get_terms()
        if not terms:
            return MasterCoverageSummaryDTO()

        term_summaries = [self.get_term_coverage(t) for t in terms]
        total_depts = sum(s.total_departments for s in term_summaries)
        completed = sum(s.completed_departments for s in term_summaries)
        pending = sum(s.pending_departments for s in term_summaries)
        failed = sum(s.failed_departments for s in term_summaries)
        quarantined = sum(s.quarantined_departments for s in term_summaries)
        total_courses = sum(s.total_courses for s in term_summaries)
        pct = round((completed / total_depts * 100), 1) if total_depts > 0 else 0.0

        return MasterCoverageSummaryDTO(
            total_terms=len(term_summaries),
            total_departments=total_depts,
            completed_departments=completed,
            pending_departments=pending,
            failed_departments=failed,
            quarantined_departments=quarantined,
            total_courses=total_courses,
            percent_complete=pct,
            terms=term_summaries,
        )

    def _conn_save_syllabi(self, conn: sqlite3.Connection, syllabi: list[CourseSyllabus]) -> int:
        if not syllabi:
            return 0
        conn.executemany(
            """
            INSERT INTO course_syllabi (
                syllabus_url, content_type, byte_size, sha256,
                etag, last_modified, raw_content, extracted_text, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))
            ON CONFLICT(syllabus_url) DO UPDATE SET
                content_type = excluded.content_type,
                byte_size = excluded.byte_size,
                sha256 = excluded.sha256,
                etag = excluded.etag,
                last_modified = excluded.last_modified,
                raw_content = CASE
                    WHEN length(excluded.raw_content) > 0 THEN excluded.raw_content
                    ELSE course_syllabi.raw_content
                END,
                extracted_text = CASE
                    WHEN length(excluded.extracted_text) > 0 THEN excluded.extracted_text
                    ELSE course_syllabi.extracted_text
                END,
                fetched_at = excluded.fetched_at
            """,
            [
                (
                    s.syllabus_url,
                    s.content_type,
                    s.byte_size,
                    s.sha256,
                    s.etag,
                    s.last_modified,
                    sqlite3.Binary(s.raw_content) if s.raw_content else b"",
                    s.extracted_text,
                    s.fetched_at,
                )
                for s in syllabi
            ],
        )
        return len(syllabi)

    def save_syllabi(self, syllabi: list[CourseSyllabus]) -> int:
        """Upsert extracted course syllabus payloads and text."""
        if not syllabi:
            return 0
        with self.db.transaction() as conn:
            return self._conn_save_syllabi(conn, syllabi)

    def _conn_touch_syllabi_fetched_at(
        self,
        conn: sqlite3.Connection,
        urls: list[str],
        fetched_at: str | None = None,
    ) -> int:
        if not urls:
            return 0
        ts = fetched_at or datetime.now(timezone.utc).isoformat()
        unique_urls = list(dict.fromkeys(u for u in urls if u))
        updated = 0
        for i in range(0, len(unique_urls), 900):
            chunk = unique_urls[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            cur = conn.execute(
                f"UPDATE course_syllabi SET fetched_at = ? WHERE syllabus_url IN ({ph})",
                [ts, *chunk],
            )
            updated += cur.rowcount
        return updated

    def touch_syllabi_fetched_at(
        self, urls: list[str], fetched_at: str | None = None
    ) -> int:
        """Advance fetched_at on revalidated (304/unchanged) syllabi without touching payload columns."""
        if not urls:
            return 0
        with self.db.transaction() as conn:
            return self._conn_touch_syllabi_fetched_at(conn, urls, fetched_at)

    def get_known_departments(self) -> list[Department]:
        """Return distinct historically seen (code, url_bolum) pairs across all terms for fallback."""
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT code, MAX(name) AS name, COALESCE(url_bolum, '') AS url_bolum
                FROM departments
                WHERE code IS NOT NULL AND code != ''
                GROUP BY code, COALESCE(url_bolum, '')
                ORDER BY code ASC, url_bolum ASC
                """
            ).fetchall()
        codes_with_bolum = {r["code"] for r in rows if r["url_bolum"]}
        return [
            Department(
                code=r["code"],
                name=r["name"] or r["code"],
                bolum=r["url_bolum"] or None,
            )
            for r in rows
            if r["url_bolum"] or r["code"] not in codes_with_bolum
        ]

    def get_syllabi_by_urls(
        self,
        urls: list[str] | None = None,
        *,
        include_raw_bytes: bool = False,
        include_text: bool = True,
    ) -> dict[str, CourseSyllabus]:
        """Load cached syllabi keyed by syllabus_url."""
        cols = (
            "syllabus_url, content_type, byte_size, sha256, etag, last_modified, "
            f"{'raw_content' if include_raw_bytes else 'NULL AS raw_content'}, "
            f"{'extracted_text' if include_text else 'NULL AS extracted_text'}, "
            "fetched_at"
        )
        with self.db.connection() as conn:
            if urls is None:
                rows = conn.execute(f"SELECT {cols} FROM course_syllabi").fetchall()
            elif not urls:
                return {}
            else:
                rows = []
                unique_urls = list(dict.fromkeys(urls))
                for i in range(0, len(unique_urls), 900):
                    chunk = unique_urls[i : i + 900]
                    ph = ",".join("?" for _ in chunk)
                    rows.extend(
                        conn.execute(
                            f"SELECT {cols} FROM course_syllabi WHERE syllabus_url IN ({ph})",
                            chunk,
                        ).fetchall()
                    )

        return {
            r["syllabus_url"]: CourseSyllabus(
                syllabus_url=r["syllabus_url"],
                content_type=r["content_type"] or "",
                byte_size=int(r["byte_size"] or 0),
                sha256=r["sha256"] or "",
                etag=r["etag"] or "",
                last_modified=r["last_modified"] or "",
                raw_content=bytes(r["raw_content"]) if r["raw_content"] else b"",
                extracted_text=r["extracted_text"] or "",
                fetched_at=r["fetched_at"],
            )
            for r in rows
        }

    def get_syllabus_by_url(
        self, url: str, *, include_raw_bytes: bool = True
    ) -> CourseSyllabus | None:
        """Fetch a single syllabus record by URL."""
        if not url:
            return None
        return self.get_syllabi_by_urls([url], include_raw_bytes=include_raw_bytes).get(url)

    def _conn_save_catalog_descriptions(
        self, conn: sqlite3.Connection, items: list[CatalogDescription]
    ) -> int:
        if not items:
            return 0
        conn.executemany(
            """
            INSERT INTO course_catalog_descriptions (
                course_code, display_code, title, en_url, tr_url,
                en_text, tr_text, canonical_text, content_hash, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))
            ON CONFLICT(course_code) DO UPDATE SET
                display_code = excluded.display_code,
                title = excluded.title,
                en_url = excluded.en_url,
                tr_url = excluded.tr_url,
                en_text = excluded.en_text,
                tr_text = excluded.tr_text,
                canonical_text = excluded.canonical_text,
                content_hash = excluded.content_hash,
                updated_at = excluded.updated_at
            """,
            [
                (
                    item.course_code,
                    item.display_code,
                    item.title,
                    item.en_url,
                    item.tr_url,
                    item.en_text,
                    item.tr_text,
                    item.canonical_text,
                    item.content_hash,
                    item.updated_at,
                )
                for item in items
            ],
        )
        return len(items)

    def save_catalog_descriptions(self, items: list[CatalogDescription]) -> int:
        """Upsert merged EN/TR university catalog descriptions by normalized course_code."""
        if not items:
            return 0
        with self.db.transaction() as conn:
            return self._conn_save_catalog_descriptions(conn, items)

    def _conn_touch_catalog_checked_at(
        self,
        conn: sqlite3.Connection,
        course_codes: list[str] | None = None,
        checked_at: str | None = None,
    ) -> int:
        ts = checked_at or datetime.now(timezone.utc).isoformat()
        if course_codes is None:
            return conn.execute(
                "UPDATE course_catalog_descriptions SET updated_at = ?",
                (ts,),
            ).rowcount
        unique_codes = list(dict.fromkeys(c for c in course_codes if c))
        if not unique_codes:
            return 0
        updated = 0
        for i in range(0, len(unique_codes), 900):
            chunk = unique_codes[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            cur = conn.execute(
                f"UPDATE course_catalog_descriptions SET updated_at = ? WHERE course_code IN ({ph})",
                [ts, *chunk],
            )
            updated += cur.rowcount
        return updated

    def touch_catalog_checked_at(
        self,
        course_codes: list[str] | None = None,
        checked_at: str | None = None,
    ) -> int:
        """Advance updated_at verification timestamp on unchanged catalog rows without content mutation."""
        with self.db.transaction() as conn:
            return self._conn_touch_catalog_checked_at(conn, course_codes, checked_at)

    def persist_scrape_cycle(
        self,
        *,
        term: str,
        departments: list[Department],
        failed_statuses: list[tuple[str, int | None, DepartmentStatus, str | None]],
        courses: list[Course],
        scraped_departments: list[str],
        syllabi: list[CourseSyllabus],
        catalog_descriptions: list[CatalogDescription],
        deltas: list[CourseDeltaEvent],
        run_id: str,
        is_active: bool | None = None,
        touched_syllabus_urls: list[str] | None = None,
        touched_catalog_codes: list[str] | None = None,
        dept_bolum_counts: dict[tuple[str, str], int] | None = None,
        discovery_source: str = "live",
        replace_fallback: bool = False,
    ) -> int:
        """Persist all artifacts of a single scrape cycle atomically in one transaction."""
        resolved_active = self.is_active_term(term) if is_active is None else is_active
        with self.db.transaction() as conn:
            self._conn_save_departments(
                conn,
                term,
                departments,
                discovery_source=discovery_source,
                replace_fallback=replace_fallback,
            )
            for dept_code, course_count, dept_status, err_msg in failed_statuses:
                self._conn_update_department_scrape_status(
                    conn,
                    term=term,
                    code=dept_code,
                    course_count=course_count,
                    status=dept_status,
                    error=err_msg,
                )
            persisted = self._conn_save_courses_and_slots(
                conn,
                term=term,
                courses=courses,
                scraped_departments=scraped_departments,
                is_active=resolved_active,
                dept_bolum_counts=dept_bolum_counts,
            )
            self._conn_save_syllabi(conn, syllabi)
            if touched_syllabus_urls:
                self._conn_touch_syllabi_fetched_at(conn, touched_syllabus_urls)
            self._conn_save_catalog_descriptions(conn, catalog_descriptions)
            if touched_catalog_codes:
                self._conn_touch_catalog_checked_at(conn, touched_catalog_codes)
            self._conn_save_deltas(conn, deltas, run_id=run_id)
            return persisted

    def get_catalog_last_updated_at(self) -> str | None:
        """Return the latest updated_at timestamp across university catalog descriptions."""
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT MAX(updated_at) AS latest FROM course_catalog_descriptions"
            ).fetchone()
        return row["latest"] if row and row["latest"] else None

    def get_catalog_descriptions(self) -> dict[str, CatalogDescription]:
        """Fetch all stored university catalog descriptions keyed by normalized course_code."""
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM course_catalog_descriptions ORDER BY course_code ASC"
            ).fetchall()
        return {
            r["course_code"]: CatalogDescription(
                course_code=r["course_code"],
                display_code=r["display_code"] or "",
                title=r["title"] or "",
                en_url=r["en_url"] or "",
                tr_url=r["tr_url"] or "",
                en_text=r["en_text"] or "",
                tr_text=r["tr_text"] or "",
                canonical_text=r["canonical_text"] or "",
                content_hash=r["content_hash"] or "",
                updated_at=r["updated_at"],
            )
            for r in rows
        }

    def get_catalog_description(self, course_code: str) -> CatalogDescription | None:
        """Fetch a single catalog description by raw or normalized course_code."""
        norm = re.sub(r"\s+", "", course_code or "").strip().upper()
        if not norm:
            return None
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM course_catalog_descriptions WHERE course_code = ?",
                (norm,),
            ).fetchone()
        if row is None:
            return None
        return CatalogDescription(
            course_code=row["course_code"],
            display_code=row["display_code"] or "",
            title=row["title"] or "",
            en_url=row["en_url"] or "",
            tr_url=row["tr_url"] or "",
            en_text=row["en_text"] or "",
            tr_text=row["tr_text"] or "",
            canonical_text=row["canonical_text"] or "",
            content_hash=row["content_hash"] or "",
            updated_at=row["updated_at"],
        )
