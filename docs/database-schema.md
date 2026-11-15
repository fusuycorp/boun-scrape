# Database Schema Specification

This document details the SQLite database design, table definitions, indexes, PRAGMAs, and persistence behavior for **boun-scrape**. Schema is defined in a single place: `src/boun_scrape/storage/database.py` (`SCHEMA_SQL`), applied via `DatabaseManager.init_db()` (called on every API server startup and by every CLI command that touches the DB).

---

## 1. Entity-Relationship Overview

```
+--------------------------+          +------------------------------------+
|       DEPARTMENTS        |          |               COURSES               |
+--------------------------+          +------------------------------------+
| code       TEXT          |          | id (PK, AUTOINCREMENT)  INTEGER    |
| name       TEXT          |          | term                    TEXT       |
| term       TEXT          |          | department               TEXT       |
| url_bolum  TEXT           |          | course_code              TEXT       |
| PK(code, term)            |          | section                  TEXT       |
+--------------------------+          | course_name               TEXT       |
                                       | instructor                TEXT       |
                                       | credits                   REAL       |
                                       | ects                      REAL       |
                                       | delivery_method            TEXT       |
                                       | exam_location              TEXT       |
                                       | exam_date                  TEXT       |
                                       | sl                         TEXT       |
                                       | required_for               TEXT       |
                                       | departments                TEXT       |
                                       | content_hash               TEXT       |
                                       | created_at                 TIMESTAMP  |
                                       | updated_at                 TIMESTAMP  |
                                       +------------+-------------------------+
                                                    | 1
                                                    | cascades on delete
                                                    | N
                                       +------------v-------------------------+
                                       |            COURSE_SLOTS              |
                                       +---------------------------------------+
                                       | id (PK, AUTOINCREMENT)  INTEGER      |
                                       | course_id (FK -> courses.id)         |
                                       | day                      TEXT        |
                                       | hour                     TEXT        |
                                       | room                     TEXT        |
                                       | slot_title                TEXT        |
                                       | instructor                TEXT        |
                                       +---------------------------------------+

+---------------------------------------+     +----------------------------------------+
|              SCRAPE_RUNS                |     |             COURSE_DELTAS               |
+---------------------------------------+     +----------------------------------------+
| run_id (PK)              TEXT          |     | id (PK, AUTOINCREMENT)   INTEGER       |
| term                     TEXT          |     | run_id                   TEXT          |
| started_at               TIMESTAMP     |     | term                     TEXT          |
| completed_at             TIMESTAMP     |     | change_type              TEXT          |
| total_departments        INTEGER       |     | course_code              TEXT          |
| total_courses            INTEGER       |     | section                  TEXT          |
| total_slots              INTEGER       |     | diff_fields              TEXT (JSON)   |
| changes_detected         INTEGER       |     | previous_data            TEXT (JSON)   |
| status                   TEXT          |     | current_data             TEXT (JSON)   |
| error_message            TEXT          |     | created_at               TIMESTAMP     |
+---------------------------------------+     +----------------------------------------+
```

`courses` maintains uniqueness per `(term, department, course_code, section)` via unique index `idx_courses_unique`. Department replacements in `save_courses_and_slots` / `persist_scrape_cycle` delete and re-insert rows scoped strictly to `scraped_departments` so transient failures or collapsed/quarantined departments never erase prior data.

---

## 2. Table Definitions (DDL)

See `SCHEMA_SQL` in `src/boun_scrape/storage/database.py` (8 tables):
- `departments`: `(code, term)` PK, `name`, `url_bolum`, `cached_at`, `last_scraped_at`, `course_count`, `last_status` (`PENDING`, `COMPLETED`, `FAILED`, `QUARANTINED`), `last_error`.
- `courses`: `id` AUTOINCREMENT PK, `term`, `department`, `course_code`, `section`, schedule/exam metadata, `desc_url`, `description_link_url`, `syllabus_url`, `syllabus_hash`, `catalog_hash`, `content_hash`, timestamps.
- `course_syllabi`: `syllabus_url` PK, `content_type`, `byte_size`, `sha256`, `etag`, `last_modified`, `raw_content` BLOB, `extracted_text` TEXT, `fetched_at`.
- `course_catalog_descriptions`: normalized `course_code` PK, `display_code`, `title`, `en_url`, `tr_url`, `en_text`, `tr_text`, `canonical_text`, `content_hash`, `updated_at`.
- `course_slots`: `id` AUTOINCREMENT PK, `course_id` FK (`ON DELETE CASCADE`), `day`, `hour`, `room`, `slot_title`, `instructor`.
- `scrape_runs`: `run_id` PK, `term`, `started_at`, `completed_at`, `total_departments`, `completed_departments`, `total_courses`, `total_slots`, `changes_detected`, `status` (`running`, `completed`, `partial`, `failed`), `error_message`.
- `course_deltas`: `id` AUTOINCREMENT PK, `run_id`, `term`, `department`, `change_type`, `course_code`, `section`, `diff_fields`, `previous_data`, `current_data`, `created_at` (ISO UTC timestamp).
- `quota_snapshots`: `id` AUTOINCREMENT PK, `term`, `course_code`, `section`, `quota_department`, `status`, `quota`, `current`, `quota_numeric`, `current_numeric`, `is_consent`, `is_unlimited`, `available`, `captured_at` (ISO UTC timestamp).

`change_type` values (`domain/events.py:ChangeType`): `ADDED`, `REMOVED`, `MODIFIED`, `SLOTS_CHANGED`, `INSTRUCTOR_CHANGED`, `ROOM_CHANGED`, `SYLLABUS_CHANGED`, `DESCRIPTION_CHANGED`.

---

## 3. Indexes

```sql
CREATE INDEX IF NOT EXISTS idx_courses_term_dept ON courses(term, department);
CREATE INDEX IF NOT EXISTS idx_courses_term_code_sec ON courses(term, course_code, section);
CREATE INDEX IF NOT EXISTS idx_course_slots_course_id ON course_slots(course_id);
CREATE INDEX IF NOT EXISTS idx_course_slots_day_hour ON course_slots(day, hour);
CREATE INDEX IF NOT EXISTS idx_course_deltas_run_id ON course_deltas(run_id);
CREATE INDEX IF NOT EXISTS idx_course_deltas_term ON course_deltas(term);
```

---

## 4. Connection PRAGMAs

Applied on every connection in `DatabaseManager.get_connection()`:

```sql
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
-- Only for on-disk databases (skipped for ':memory:'):
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
```

WAL mode allows concurrent readers alongside a single writer without blocking, which matters because the API server, CLI commands, and the background scheduler daemon may all open connections against the same database file. `busy_timeout = 5000` gives writers up to 5 seconds to acquire a lock before failing with `SQLITE_BUSY`, instead of failing immediately.

There is no bulk-insert PRAGMA relaxation (no `synchronous = OFF` / `journal_mode = MEMORY`) — durability is preferred over raw insert throughput, and a full term's courses/slots typically number in the low thousands, not requiring it.

---

## 5. Write Path: Atomic Cycle Persistence

`CourseRepository.persist_scrape_cycle(...)` (`storage/repository.py`) runs inside a single `DatabaseManager.transaction()`, persisting department metadata, failed/quarantined statuses, succeeded-department course/slot replacements (re-populating canonical `course.id` on every saved `Course`), dirty/changed `course_syllabi`, changed `course_catalog_descriptions`, and `course_deltas` atomically. If any write raises, the entire cycle rolls back cleanly.

---

## 6. Standard Query Patterns

### 6.1 Filtered, paginated course search (`CourseRepository.get_courses`)
Builds a dynamic `WHERE` clause from `CourseFilterParams` (term, department, course_code, instructor, day, hour, room, slot_title, keyword), counts total matches, then fetches one page of `courses` rows plus all matching `course_slots` in a second query (avoiding a row-multiplying `JOIN`):

```sql
SELECT COUNT(*) AS total FROM courses c WHERE ...;

SELECT c.* FROM courses c WHERE ...
ORDER BY c.course_code ASC, c.section ASC, c.id ASC
LIMIT ? OFFSET ?;

SELECT * FROM course_slots
WHERE course_id IN (...)
ORDER BY course_id, id ASC;
```

Day/hour/room/slot_title filters use a correlated `EXISTS` subquery against `course_slots` rather than a `JOIN`, so a course with multiple matching slots isn't duplicated in the result set.

### 6.2 Terms list (union of courses and departments)
```sql
SELECT DISTINCT term FROM courses
UNION
SELECT DISTINCT term FROM departments
ORDER BY term DESC;
```

### 6.3 `GET /api/v1/stats` aggregate counts
```sql
SELECT COUNT(*) FROM courses;
SELECT COUNT(*) FROM course_slots;
```
Response fields: `total_courses`, `total_slots` (from the queries above), `total_departments` /
`total_terms` (derived from `CourseRepository.get_departments()` / `get_terms()` in Python, not a
single SQL aggregate query), and `last_scraped` (the most recent `scrape_runs.completed_at`).
