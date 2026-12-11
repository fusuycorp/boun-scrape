"""SQLite database connection manager and schema initialization."""

import logging
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from boun_scrape.domain.models import SessionType
from boun_scrape.scraper.slot_tokenizer import classify_session_type

logger = logging.getLogger(__name__)


def format_utc_z(dt: datetime | None = None) -> str:
    """Format a datetime as fixed-width 27-char UTC Z string (YYYY-MM-DDTHH:MM:SS.ffffffZ)."""
    if dt is None:
        target = datetime.now(UTC)
    elif dt.tzinfo is None:
        target = dt.replace(tzinfo=UTC)
    else:
        target = dt.astimezone(UTC)
    return target.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def normalize_utc_timestamp(ts: str | None) -> str | None:
    """Normalize timestamp string/epoch to canonical 27-char UTC Z string for SQLite comparison."""
    if ts is None:
        return None
    raw = ts.strip()
    if not raw:
        return None
    try:
        if raw.replace(".", "", 1).isdigit() and not ("-" in raw or ":" in raw):
            dt = datetime.fromtimestamp(float(raw), tz=UTC)
            return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        norm = raw[:-1] + "+00:00" if (raw.endswith("Z") or raw.endswith("z")) else raw
        if " " in norm and "T" not in norm:
            norm = norm.replace(" ", "T", 1)

        dt = datetime.fromisoformat(norm)
        return format_utc_z(dt)
    except (ValueError, TypeError, OverflowError):
        return raw
SCHEMA_SQL = """
-- Departments table
CREATE TABLE IF NOT EXISTS departments (
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    term TEXT NOT NULL,
    url_bolum TEXT NOT NULL DEFAULT '',
    discovery_source TEXT NOT NULL DEFAULT 'live',
    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_scraped_at TIMESTAMP,
    course_count INTEGER DEFAULT 0,
    last_status TEXT DEFAULT 'PENDING',
    last_error TEXT,
    PRIMARY KEY(code, term, url_bolum)
);

-- Courses table
CREATE TABLE IF NOT EXISTS courses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    term TEXT NOT NULL,
    department TEXT NOT NULL,
    course_code TEXT NOT NULL,
    section TEXT NOT NULL,
    course_name TEXT,
    instructor TEXT,
    credits REAL,
    ects REAL,
    delivery_method TEXT,
    exam_location TEXT,
    exam_date TEXT,
    sl TEXT,
    required_for TEXT,
    departments TEXT,
    desc_url TEXT,
    description_link_url TEXT,
    syllabus_url TEXT,
    syllabus_hash TEXT,
    catalog_hash TEXT,
    content_hash TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Course syllabi store (deduplicated by syllabus_url)
CREATE TABLE IF NOT EXISTS course_syllabi (
    syllabus_url TEXT PRIMARY KEY,
    content_type TEXT,
    byte_size INTEGER DEFAULT 0,
    sha256 TEXT,
    etag TEXT,
    last_modified TEXT,
    raw_content BLOB,
    extracted_text TEXT,
    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- University catalog course descriptions (merged EN/TR by normalized course_code)
CREATE TABLE IF NOT EXISTS course_catalog_descriptions (
    course_code TEXT PRIMARY KEY,
    display_code TEXT,
    title TEXT,
    en_url TEXT,
    tr_url TEXT,
    en_text TEXT,
    tr_text TEXT,
    canonical_text TEXT,
    content_hash TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Course slots table
CREATE TABLE IF NOT EXISTS course_slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    day TEXT,
    hour TEXT,
    room TEXT,
    session_type TEXT NOT NULL DEFAULT 'class',
    slot_order INTEGER NOT NULL DEFAULT 0,
    slot_title TEXT,
    instructor TEXT
);

-- Scrape runs summary table
CREATE TABLE IF NOT EXISTS scrape_runs (
    run_id TEXT PRIMARY KEY,
    term TEXT,
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    total_departments INTEGER DEFAULT 0,
    completed_departments INTEGER DEFAULT 0,
    total_courses INTEGER DEFAULT 0,
    total_slots INTEGER DEFAULT 0,
    changes_detected INTEGER DEFAULT 0,
    status TEXT,
    error_message TEXT
);

-- Course deltas table
CREATE TABLE IF NOT EXISTS course_deltas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    term TEXT,
    department TEXT NOT NULL DEFAULT '',
    change_type TEXT,
    course_code TEXT,
    section TEXT,
    diff_fields TEXT,
    previous_data TEXT,
    current_data TEXT,
    created_at TIMESTAMP DEFAULT (strftime('%Y-%m-%dT%H:%M:%f000Z', 'now'))
);

-- Quota snapshot log (append-only; one row per captured department-quota line per scrape)
CREATE TABLE IF NOT EXISTS quota_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    term TEXT NOT NULL,
    course_code TEXT NOT NULL,
    section TEXT NOT NULL,
    quota_department TEXT,
    status TEXT,
    quota TEXT,
    current TEXT,
    quota_numeric INTEGER,
    current_numeric INTEGER,
    is_consent INTEGER DEFAULT 0,
    is_unlimited INTEGER DEFAULT 0,
    available INTEGER,
    captured_at TIMESTAMP DEFAULT (strftime('%Y-%m-%dT%H:%M:%f000Z', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_courses_term_dept ON courses(term, department);
CREATE INDEX IF NOT EXISTS idx_courses_pagination ON courses(term, course_code, section, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_courses_unique ON courses(term, department, course_code, section);
CREATE INDEX IF NOT EXISTS idx_course_slots_course_id ON course_slots(course_id);
CREATE INDEX IF NOT EXISTS idx_course_slots_day_hour ON course_slots(day, hour);
CREATE INDEX IF NOT EXISTS idx_course_deltas_run_id ON course_deltas(run_id);
CREATE INDEX IF NOT EXISTS idx_course_deltas_created_at ON course_deltas(created_at);
CREATE INDEX IF NOT EXISTS idx_course_deltas_term_created ON course_deltas(term, created_at);
CREATE INDEX IF NOT EXISTS idx_course_deltas_created_at_id ON course_deltas(created_at, id);
CREATE INDEX IF NOT EXISTS idx_course_deltas_term_created_id ON course_deltas(term, created_at, id);
CREATE INDEX IF NOT EXISTS idx_quota_snapshots_term_code_sec ON quota_snapshots(term, course_code, section);
CREATE INDEX IF NOT EXISTS idx_quota_snapshots_captured_at ON quota_snapshots(captured_at);
CREATE INDEX IF NOT EXISTS idx_quota_snapshots_term_captured ON quota_snapshots(term, captured_at);
CREATE INDEX IF NOT EXISTS idx_quota_snapshots_captured_at_id ON quota_snapshots(captured_at, id);
CREATE INDEX IF NOT EXISTS idx_quota_snapshots_term_captured_id ON quota_snapshots(term, captured_at, id);
"""

class DatabaseManager:
    """Manages SQLite database connections, PRAGMA configuration, and schema."""

    def __init__(self, db_path: str = "schedules.db") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    def get_connection(self) -> sqlite3.Connection:
        """Create and configure a new SQLite connection with optimal PRAGMAs."""
        try:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row

            # Apply database PRAGMAs
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            if self.db_path != ":memory:":
                conn.execute("PRAGMA synchronous = NORMAL;")
                conn.execute("PRAGMA cache_size = -16384;")
                conn.execute("PRAGMA temp_store = MEMORY;")
                conn.execute("PRAGMA mmap_size = 134217728;")
                conn.execute("PRAGMA wal_autocheckpoint = 1000;")

            return conn
        except sqlite3.OperationalError as e:
            if "readonly" in str(e).lower() and self.db_path != ":memory:":
                import os

                uid = os.getuid() if hasattr(os, "getuid") else "unknown"
                logger.critical(
                    "SQLite database '%s' is not writable by UID %s. "
                    "Ensure volume mounts on the host are owned by UID %s: %s",
                    self.db_path,
                    uid,
                    uid,
                    e,
                )
            raise

    @contextmanager
    def connection(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager yielding a managed connection."""
        conn = self.get_connection()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager yielding a connection within an IMMEDIATE commit/rollback transaction."""
        conn = self.get_connection()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Initialize SQLite database tables and indexes."""
        with self.connection() as conn:
            if self.db_path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(SCHEMA_SQL)
            self._migrate_schema(conn)
            conn.execute("PRAGMA optimize;")

    def _add_missing_columns(
        self,
        conn: sqlite3.Connection,
        table: str,
        expected_cols: list[tuple[str, str]],
    ) -> set[str]:
        """Add missing columns to an existing SQLite table and return initial columns."""
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for col, col_def in expected_cols:
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")
                conn.commit()
        return existing

    def _backfill_slot_session_types(self, conn: sqlite3.Connection) -> None:
        """Backfill typed session_type ('class'|'ps'|'lab') on legacy course_slots rows."""
        rows = conn.execute(
            """
            SELECT s.id, s.slot_title, c.course_name
            FROM course_slots AS s
            LEFT JOIN courses AS c ON c.id = s.course_id
            WHERE (s.session_type IS NULL OR s.session_type = '' OR s.session_type = 'class')
              AND s.slot_title IS NOT NULL
              AND trim(s.slot_title) != ''
              AND length(trim(s.slot_title)) <= 32
            """
        ).fetchall()
        updates: list[tuple[str, int]] = []
        for row in rows:
            title = str(row["slot_title"] or "").strip()
            course_name = str(row["course_name"] or "").strip()
            is_cont = bool(course_name) and title.lower() != course_name.lower()
            st = classify_session_type(title, is_continuation=is_cont)
            if st != SessionType.CLASS:
                updates.append((st.value, int(row["id"])))
        if updates:
            conn.executemany(
                "UPDATE course_slots SET session_type = ? WHERE id = ?", updates
            )

    def _backfill_slot_orders(self, conn: sqlite3.Connection) -> None:
        """Assign deterministic 0-based slot_order for legacy multi-slot courses still at 0."""
        conn.execute(
            """
            WITH legacy_courses AS (
                SELECT course_id
                FROM course_slots
                GROUP BY course_id
                HAVING COUNT(*) > 1 AND MAX(COALESCE(slot_order, 0)) = 0
            ),
            numbered AS (
                SELECT
                    s.id AS slot_id,
                    ROW_NUMBER() OVER (PARTITION BY s.course_id ORDER BY s.id ASC) - 1 AS seq
                FROM course_slots AS s
                JOIN legacy_courses AS lc ON lc.course_id = s.course_id
            )
            UPDATE course_slots
            SET slot_order = numbered.seq
            FROM numbered
            WHERE course_slots.id = numbered.slot_id
            """
        )

    def _backfill_column_timestamps(
        self, conn: sqlite3.Connection, table: str, column: str
    ) -> None:
        """Backfill legacy timestamp rows into canonical 27-char UTC Z format."""
        rows = conn.execute(
            f"SELECT id, {column} FROM {table} "
            f"WHERE {column} IS NOT NULL AND (length({column}) != 27 OR {column} NOT GLOB '????-??-??T??:??:??.??????Z')"
        ).fetchall()
        updates: list[tuple[str, int]] = []
        for row in rows:
            raw = row[1]
            norm = normalize_utc_timestamp(raw)
            if norm and norm != raw:
                updates.append((norm, row[0]))
        if updates:
            conn.executemany(f"UPDATE {table} SET {column} = ? WHERE id = ?", updates)

    def _backfill_legacy_data(self, conn: sqlite3.Connection) -> None:
        """Apply idempotent timestamp, department, session_type, order, and slot-room backfills."""
        try:
            self._backfill_column_timestamps(conn, "quota_snapshots", "captured_at")
            self._backfill_column_timestamps(conn, "course_deltas", "created_at")
            conn.execute(
                "UPDATE course_deltas SET department = substr(course_code, 1, instr(course_code, ' ') - 1) "
                "WHERE (department IS NULL OR department = '') AND course_code LIKE '% %'"
            )
            self._backfill_slot_session_types(conn)
            self._backfill_slot_orders(conn)
            eff_prev_title_expr = """
                COALESCE(
                    NULLIF(trim(prev.slot_title), ''),
                    (
                        SELECT anc.slot_title
                        FROM course_slots AS anc
                        WHERE anc.course_id = prev.course_id
                          AND anc.day = prev.day
                          AND anc.session_type = prev.session_type
                          AND anc.room = prev.room
                          AND cast(anc.hour AS INTEGER) < cast(prev.hour AS INTEGER)
                          AND anc.slot_title IS NOT NULL
                          AND trim(anc.slot_title) != ''
                        ORDER BY cast(anc.hour AS INTEGER) DESC, anc.id DESC
                        LIMIT 1
                    )
                )
            """
            slot_match_cond = f"""
                prev.course_id = course_slots.course_id
                AND prev.day = course_slots.day
                AND prev.session_type = course_slots.session_type
                AND cast(prev.hour AS INTEGER) = cast(course_slots.hour AS INTEGER) - 1
                AND prev.room IS NOT NULL
                AND prev.room != ''
                AND upper(prev.room) NOT IN ('N/A', 'TBA')
                AND (
                    course_slots.slot_title IS NULL
                    OR trim(course_slots.slot_title) = ''
                    OR ({eff_prev_title_expr}) IS NULL
                    OR lower(trim(course_slots.slot_title)) = lower(trim({eff_prev_title_expr}))
                )
            """
            slot_forward_fill_sql = f"""
                UPDATE course_slots
                SET room = (
                    SELECT prev.room
                    FROM course_slots AS prev
                    WHERE {slot_match_cond}
                    ORDER BY prev.id DESC
                    LIMIT 1
                )
                WHERE (room IS NULL OR room = '' OR upper(room) = 'N/A')
                  AND cast(hour AS INTEGER) > 0
                  AND EXISTS (
                      SELECT 1
                      FROM course_slots AS prev
                      WHERE {slot_match_cond}
                  )
            """
            for _ in range(14):
                if conn.execute(slot_forward_fill_sql).rowcount <= 0:
                    break
            conn.commit()
        except sqlite3.OperationalError:
            pass

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        """Apply additive column migrations for databases created before columns existed."""
        self._add_missing_columns(
            conn,
            "scrape_runs",
            [
                ("term", "TEXT"),
                ("started_at", "TIMESTAMP"),
                ("completed_at", "TIMESTAMP"),
                ("total_departments", "INTEGER DEFAULT 0"),
                ("completed_departments", "INTEGER DEFAULT 0"),
                ("total_courses", "INTEGER DEFAULT 0"),
                ("total_slots", "INTEGER DEFAULT 0"),
                ("changes_detected", "INTEGER DEFAULT 0"),
                ("status", "TEXT"),
                ("error_message", "TEXT"),
            ],
        )
        dept_cols = self._add_missing_columns(
            conn,
            "departments",
            [
                ("url_bolum", "TEXT NOT NULL DEFAULT ''"),
                ("discovery_source", "TEXT NOT NULL DEFAULT 'live'"),
                ("cached_at", "TIMESTAMP"),
                ("last_scraped_at", "TIMESTAMP"),
                ("course_count", "INTEGER DEFAULT 0"),
                ("last_status", "TEXT DEFAULT 'PENDING'"),
                ("last_error", "TEXT"),
            ],
        )
        if "cached_at" not in dept_cols:
            conn.execute("UPDATE departments SET cached_at = CURRENT_TIMESTAMP WHERE cached_at IS NULL")
            conn.commit()
        if "discovery_source" not in dept_cols:
            conn.execute("UPDATE departments SET discovery_source = 'live' WHERE discovery_source IS NULL")
            conn.commit()

        course_cols = self._add_missing_columns(
            conn,
            "courses",
            [
                ("course_name", "TEXT"),
                ("instructor", "TEXT"),
                ("credits", "REAL"),
                ("ects", "REAL"),
                ("delivery_method", "TEXT"),
                ("exam_location", "TEXT"),
                ("exam_date", "TEXT"),
                ("sl", "TEXT"),
                ("required_for", "TEXT"),
                ("departments", "TEXT"),
                ("desc_url", "TEXT"),
                ("description_link_url", "TEXT"),
                ("syllabus_url", "TEXT"),
                ("syllabus_hash", "TEXT"),
                ("catalog_hash", "TEXT"),
                ("content_hash", "TEXT"),
                ("created_at", "TIMESTAMP"),
                ("updated_at", "TIMESTAMP"),
            ],
        )
        if "created_at" not in course_cols:
            conn.execute("UPDATE courses SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL")
            conn.commit()
        if "updated_at" not in course_cols:
            conn.execute("UPDATE courses SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL")
            conn.commit()

        self._add_missing_columns(
            conn,
            "course_slots",
            [
                ("day", "TEXT"),
                ("hour", "TEXT"),
                ("room", "TEXT"),
                ("session_type", "TEXT NOT NULL DEFAULT 'class'"),
                ("slot_order", "INTEGER NOT NULL DEFAULT 0"),
                ("slot_title", "TEXT"),
                ("instructor", "TEXT"),
            ],
        )
        self._add_missing_columns(
            conn, "course_deltas", [("department", "TEXT NOT NULL DEFAULT ''")]
        )

        for index_sql in (
            "DROP INDEX IF EXISTS idx_courses_term_code_sec",
            "DROP INDEX IF EXISTS idx_course_deltas_term",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_courses_unique ON courses (term, department, course_code, section)",
            "CREATE INDEX IF NOT EXISTS idx_courses_pagination ON courses (term, course_code, section, id)",
            "CREATE INDEX IF NOT EXISTS idx_course_deltas_created_at ON course_deltas(created_at)",
            "CREATE INDEX IF NOT EXISTS idx_course_deltas_term_created ON course_deltas(term, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_course_deltas_term_dept ON course_deltas(term, department)",
            "CREATE INDEX IF NOT EXISTS idx_quota_snapshots_term_captured ON quota_snapshots(term, captured_at)",
            "CREATE INDEX IF NOT EXISTS idx_departments_term ON departments(term)",
            "CREATE INDEX IF NOT EXISTS idx_scrape_runs_term_started ON scrape_runs(term, started_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_scrape_runs_started ON scrape_runs(started_at DESC)",
            "DROP INDEX IF EXISTS idx_course_deltas_created_at_iso",
            "DROP INDEX IF EXISTS idx_course_deltas_term_created_iso",
            "DROP INDEX IF EXISTS idx_quota_snapshots_captured_at_iso",
            "DROP INDEX IF EXISTS idx_quota_snapshots_term_captured_iso",
            "CREATE INDEX IF NOT EXISTS idx_course_deltas_created_at_id ON course_deltas(created_at, id)",
            "CREATE INDEX IF NOT EXISTS idx_course_deltas_term_created_id ON course_deltas(term, created_at, id)",
            "CREATE INDEX IF NOT EXISTS idx_quota_snapshots_captured_at_id ON quota_snapshots(captured_at, id)",
            "CREATE INDEX IF NOT EXISTS idx_quota_snapshots_term_captured_id ON quota_snapshots(term, captured_at, id)",
        ):
            conn.execute(index_sql)

        self._backfill_legacy_data(conn)
        self._migrate_departments_pk(conn)
        self._migrate_course_slots_fk(conn)

    def _begin_immediate_with_retry(self, conn: sqlite3.Connection) -> bool:
        """Acquire BEGIN IMMEDIATE lock with bounded exponential retry for WAL contention."""
        for attempt in range(3):
            try:
                conn.execute("BEGIN IMMEDIATE")
                return True
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 2:
                    time.sleep(0.05 * (2**attempt))
                    continue
                logger.warning("course_slots FK migration: BEGIN IMMEDIATE failed (%s)", exc)
                raise
        return False

    def _has_valid_course_slots_fk(self, conn: sqlite3.Connection) -> bool:
        try:
            fk_rows = conn.execute("PRAGMA foreign_key_list(course_slots)").fetchall()
        except sqlite3.OperationalError:
            return True
        if not fk_rows or not all(
            r["table"] == "courses" and r["from"] == "course_id" and r["to"] == "id" and r["on_delete"] == "CASCADE"
            for r in fk_rows
        ):
            return False
        col_info = {r["name"]: r for r in conn.execute("PRAGMA table_info(course_slots)").fetchall()}
        course_id_row = col_info.get("course_id")
        return course_id_row is not None and course_id_row["notnull"] == 1

    _COURSE_SLOTS_FK_MIGRATION_STMTS: tuple[str, ...] = (
        """
        CREATE TABLE IF NOT EXISTS course_slots_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
            day TEXT,
            hour TEXT,
            room TEXT,
            session_type TEXT NOT NULL DEFAULT 'class',
            slot_order INTEGER NOT NULL DEFAULT 0,
            slot_title TEXT,
            instructor TEXT
        )
        """,
        """
        INSERT OR IGNORE INTO course_slots_new (id, course_id, day, hour, room, session_type, slot_order, slot_title, instructor)
            SELECT id, course_id, day, hour, room, COALESCE(session_type, 'class'), COALESCE(slot_order, 0), slot_title, instructor FROM course_slots
        """,
        "DROP TABLE course_slots",
        "ALTER TABLE course_slots_new RENAME TO course_slots",
        "CREATE INDEX IF NOT EXISTS idx_course_slots_course_id ON course_slots(course_id)",
        "CREATE INDEX IF NOT EXISTS idx_course_slots_day_hour ON course_slots(day, hour)",
    )

    def _run_fk_migration_tx(self, conn: sqlite3.Connection) -> None:
        if not self._begin_immediate_with_retry(conn):
            return
        for stmt in self._COURSE_SLOTS_FK_MIGRATION_STMTS:
            conn.execute(stmt)
        if conn.in_transaction:
            conn.execute("COMMIT")
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            logger.warning("course_slots FK migration: %d violations after rebuild (best-effort)", len(violations))

    def _migrate_course_slots_fk(self, conn: sqlite3.Connection) -> None:
        """Recreate course_slots with correct ON DELETE CASCADE if legacy FK detected."""
        if self._has_valid_course_slots_fk(conn):
            return
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
            self._run_fk_migration_tx(conn)
        except sqlite3.OperationalError as exc:
            if "no transaction" in str(exc).lower():
                logger.warning("course_slots FK migration commit benign: %s", exc)
            else:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except Exception as exc:
            logger.warning("course_slots FK migration failed: %s", exc)
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _has_valid_departments_pk(self, conn: sqlite3.Connection) -> bool:
        try:
            col_rows = conn.execute("PRAGMA table_info(departments)").fetchall()
        except sqlite3.OperationalError:
            return True
        if not col_rows:
            return True
        pk_cols = [r["name"] for r in sorted(col_rows, key=lambda r: r["pk"]) if r["pk"] > 0]
        by_name = {r["name"]: r for r in col_rows}
        url_bolum_col = by_name.get("url_bolum")
        return (
            pk_cols == ["code", "term", "url_bolum"]
            and url_bolum_col is not None
            and url_bolum_col["notnull"] == 1
        )

    def _migrate_departments_pk(self, conn: sqlite3.Connection) -> None:
        """Idempotently rebuild departments with composite PRIMARY KEY(code, term, url_bolum)."""
        if self._has_valid_departments_pk(conn):
            return
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(departments)").fetchall()}
        bolum_expr = (
            "COALESCE(NULLIF(TRIM(url_bolum), ''), NULLIF(TRIM(bolum), ''), '')"
            if "bolum" in existing_cols
            else "COALESCE(TRIM(url_bolum), '')"
        )
        source_expr = (
            "COALESCE(NULLIF(discovery_source, ''), 'live')"
            if "discovery_source" in existing_cols
            else "'live'"
        )
        try:
            if not self._begin_immediate_with_retry(conn):
                return
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS departments_new (
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    term TEXT NOT NULL,
                    url_bolum TEXT NOT NULL DEFAULT '',
                    discovery_source TEXT NOT NULL DEFAULT 'live',
                    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_scraped_at TIMESTAMP,
                    course_count INTEGER DEFAULT 0,
                    last_status TEXT DEFAULT 'PENDING',
                    last_error TEXT,
                    PRIMARY KEY(code, term, url_bolum)
                )
                """
            )
            conn.execute(
                f"""
                INSERT OR REPLACE INTO departments_new (
                    code, name, term, url_bolum, discovery_source,
                    cached_at, last_scraped_at, course_count, last_status, last_error
                )
                SELECT
                    COALESCE(code, ''),
                    COALESCE(name, code, ''),
                    COALESCE(term, ''),
                    {bolum_expr},
                    {source_expr},
                    COALESCE(cached_at, CURRENT_TIMESTAMP),
                    last_scraped_at,
                    COALESCE(course_count, 0),
                    COALESCE(last_status, 'PENDING'),
                    last_error
                FROM departments
                WHERE code IS NOT NULL AND code != '' AND term IS NOT NULL AND term != ''
                """
            )
            conn.execute("DROP TABLE departments")
            conn.execute("ALTER TABLE departments_new RENAME TO departments")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_departments_term ON departments(term)")
            if conn.in_transaction:
                conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            if "no transaction" in str(exc).lower():
                logger.warning("departments PK migration commit benign: %s", exc)
            else:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except Exception as exc:
            logger.warning("departments PK migration failed: %s", exc)
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
