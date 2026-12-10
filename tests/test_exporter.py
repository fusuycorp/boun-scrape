"""Unit and integration tests for data export pipeline (JSON, CSV, SQLite, Deltas)."""

import csv
import json
import sqlite3
from pathlib import Path
import pytest

from boun_scrape.domain.events import ChangeType, CourseDeltaEvent
from boun_scrape.domain.models import CatalogDescription, Course, CourseSlot, CourseSyllabus, SessionType
from boun_scrape.pipeline.exporter import (
    CSV_FIELDNAMES,
    export_corpus_json,
    export_courses_csv,
    export_courses_json,
    export_courses_sqlite,
    export_deltas_json,
    export_all_terms,
    generate_all_exports,
    prune_old_exports,
)
from boun_scrape.storage.database import DatabaseManager
from boun_scrape.storage.repository import CourseRepository


@pytest.fixture
def sample_courses() -> list[Course]:
    c1 = Course(
        term="2024/2025-1",
        department="CMPE",
        course_code="CMPE 150",
        section="01",
        course_name="INTRODUCTION TO COMPUTING",
        instructor="SUZAN USKUDARLI",
        credits=3.0,
        ects=6.0,
        delivery_method="Face to Face",
        exam_location="NH101",
        exam_date="15.01.2025",
        sl="N/A",
        required_for="CMPE, EE",
        departments="ALL",
        slots=[
            CourseSlot(
                day="M",
                hour="1",
                room="NH101",
                slot_title="INTRODUCTION TO COMPUTING",
                instructor="SUZAN USKUDARLI",
            ),
            CourseSlot(
                day="W",
                hour="2",
                room="NH102",
                slot_title="INTRODUCTION TO COMPUTING",
                instructor="SUZAN USKUDARLI",
            ),
            CourseSlot(
                day="Th",
                hour="7",
                room="LAB1",
                slot_title="LAB",
                instructor="ASST. TA",
            ),
        ],
    )

    c2 = Course(
        term="2024/2025-1",
        department="MATH",
        course_code="MATH 492",
        section="01",
        course_name="PROJECT / TÜRKÇE KARAKTERLER: İŞĞÖÜÇ",
        instructor="PROF. DR. ÖĞRETİM ÜYESİ",
        credits=0.0,
        ects=4.0,
        delivery_method="Face to Face",
        slots=[],
    )

    return [c1, c2]


@pytest.fixture
def sample_deltas() -> list[CourseDeltaEvent]:
    return [
        CourseDeltaEvent(
            change_type=ChangeType.ADDED,
            term="2024/2025-1",
            department="CMPE",
            course_code="CMPE 150",
            section="01",
            timestamp="2025-01-15T12:00:00Z",
            old_value=None,
            new_value={"course_code": "CMPE 150", "instructor": "SUZAN USKUDARLI"},
            details="Course CMPE 150.01 was added.",
        ),
        CourseDeltaEvent(
            change_type=ChangeType.INSTRUCTOR_CHANGED,
            term="2024/2025-1",
            department="MATH",
            course_code="MATH 101",
            section="01",
            timestamp="2025-01-15T12:05:00Z",
            old_value={"instructor": "OLD PROF"},
            new_value={"instructor": "NEW PROF"},
            details="Instructor changed.",
        ),
    ]


class TestExportJson:
    """Tests for structured JSON course catalog export."""

    def test_export_courses_json(self, sample_courses: list[Course], tmp_path: Path) -> None:
        target = tmp_path / "exports" / "courses.json"
        res_path = export_courses_json(sample_courses, target)

        assert res_path == target
        assert target.is_file()

        data = json.loads(target.read_text(encoding="utf-8"))
        assert len(data) == 2
        assert data[0]["course_code"] == "CMPE 150"
        assert len(data[0]["slots"]) == 3
        assert data[0]["slots"][0]["room"] == "NH101"
        assert data[1]["course_code"] == "MATH 492"
        assert data[1]["slots"] == []

    def test_export_courses_json_empty(self, tmp_path: Path) -> None:
        target = tmp_path / "empty.json"
        export_courses_json([], target)
        assert json.loads(target.read_text(encoding="utf-8")) == []


class TestExportCsv:
    """Tests for flattened CSV export matching legacy schema."""

    def test_export_courses_csv_headers_and_flattening(
        self, sample_courses: list[Course], tmp_path: Path
    ) -> None:
        target = tmp_path / "exports" / "courses.csv"
        res_path = export_courses_csv(sample_courses, target)

        assert res_path == target
        assert target.is_file()

        with open(target, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            assert reader.fieldnames == CSV_FIELDNAMES
            rows = list(reader)

        # c1 has 3 slots -> 3 rows; c2 has 0 slots -> 1 row. Total 4 rows
        assert len(rows) == 4

        # c1 slot 1
        assert rows[0]["course_code"] == "CMPE 150"
        assert rows[0]["day"] == "M"
        assert rows[0]["hour"] == "1"
        assert rows[0]["room"] == "NH101"
        assert rows[0]["slot_title"] == "INTRODUCTION TO COMPUTING"
        assert rows[0]["slot_instructor"] == "SUZAN USKUDARLI"

        # c1 slot 3 (Lab with different instructor)
        assert rows[2]["day"] == "Th"
        assert rows[2]["hour"] == "7"
        assert rows[2]["room"] == "LAB1"
        assert rows[2]["slot_title"] == "LAB"
        assert rows[2]["slot_instructor"] == "ASST. TA"

        # c2 (0 slots -> blank slot columns, preserved Turkish characters)
        assert rows[3]["course_code"] == "MATH 492"
        assert "İŞĞÖÜÇ" in rows[3]["course_name"]
        assert rows[3]["day"] == ""
        assert rows[3]["hour"] == ""
        assert rows[3]["room"] == ""
        assert rows[3]["slot_title"] == ""
        assert rows[3]["slot_instructor"] == ""

    def test_export_courses_csv_formula_injection_sanitized(self, tmp_path: Path) -> None:
        malicious_course = Course(
            term="2024/2025-1",
            department="CMPE",
            course_code="=1+1",
            section="01",
            course_name="@calc.exe",
            instructor="+HACKER",
            credits="-3",
        )
        target = tmp_path / "sanitized.csv"
        export_courses_csv([malicious_course], target)

        with open(target, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            row = next(reader)

        assert row["course_code"] == "'=1+1"
        assert row["course_name"] == "'@calc.exe"
        assert row["instructor"] == "'+HACKER"
        assert row["credits"] == "'-3"


class TestExportSqlite:
    """Tests for standalone SQLite database file export."""

    def test_export_courses_sqlite(
        self, sample_courses: list[Course], tmp_path: Path
    ) -> None:
        target = tmp_path / "db" / "courses.db"
        res_path = export_courses_sqlite("2024/2025-1", sample_courses, target)

        assert res_path == target
        assert target.is_file()

        # Connect and verify content via repository
        db_mgr = DatabaseManager(str(target))
        repo = CourseRepository(db_mgr)

        courses = repo.get_courses_by_term("2024/2025-1")
        assert len(courses) == 2
        cmpe = next(c for c in courses if c.course_code == "CMPE 150")
        assert len(cmpe.slots) == 3
        assert cmpe.slots[0].room == "NH101"

    def test_export_courses_sqlite_overwrite(
        self, sample_courses: list[Course], tmp_path: Path
    ) -> None:
        target = tmp_path / "courses.db"
        export_courses_sqlite("2024/2025-1", sample_courses, target)
        assert target.is_file()

        # Re-export with single course
        export_courses_sqlite("2024/2025-1", [sample_courses[0]], target)
        db_mgr = DatabaseManager(str(target))
        repo = CourseRepository(db_mgr)
        courses = repo.get_courses_by_term("2024/2025-1")
        assert len(courses) == 1


class TestExportDeltas:
    """Tests for serializing CourseDeltaEvent to JSON."""

    def test_export_deltas_json(
        self, sample_deltas: list[CourseDeltaEvent], tmp_path: Path
    ) -> None:
        target = tmp_path / "deltas.json"
        res_path = export_deltas_json(sample_deltas, target)

        assert res_path == target
        assert target.is_file()

        data = json.loads(target.read_text(encoding="utf-8"))
        assert len(data) == 2
        assert data[0]["change_type"] == "ADDED"
        assert data[0]["course_code"] == "CMPE 150"
        assert data[1]["change_type"] == "INSTRUCTOR_CHANGED"


class TestGenerateAllExports:
    """Tests for the high-level generate_all_exports function."""

    def test_generate_all_exports(
        self,
        sample_courses: list[Course],
        sample_deltas: list[CourseDeltaEvent],
        tmp_path: Path,
    ) -> None:
        export_dir = tmp_path / "all_exports"
        exports = generate_all_exports(
            term="2024/2025-1",
            courses=sample_courses,
            deltas=sample_deltas,
            output_dir=export_dir,
        )

        assert "json" in exports
        assert "csv" in exports
        assert "sqlite" in exports
        assert "deltas" in exports

        assert exports["json"].is_file()
        assert exports["csv"].is_file()
        assert exports["sqlite"].is_file()
        assert exports["deltas"].is_file()

        assert "courses_2024_2025-1.json" in str(exports["json"])
        assert "courses_2024_2025-1.csv" in str(exports["csv"])
        assert "courses_2024_2025-1.db" in str(exports["sqlite"])
        assert "deltas_2024_2025-1.json" in str(exports["deltas"])

    def test_generate_all_exports_without_deltas(
        self, sample_courses: list[Course], tmp_path: Path
    ) -> None:
        export_dir = tmp_path / "no_deltas"
        exports = generate_all_exports(
            term="2024/2025-1",
            courses=sample_courses,
            deltas=None,
            output_dir=export_dir,
        )

        assert "json" in exports
        assert "csv" in exports
        assert "sqlite" in exports
        assert "deltas" not in exports

    def test_export_deltas_json_atomic_replacement(
        self, sample_deltas: list[CourseDeltaEvent], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os
        replaced = False
        orig_replace = os.replace

        def mock_replace(src, dst):
            nonlocal replaced
            replaced = True
            return orig_replace(src, dst)

        monkeypatch.setattr(os, "replace", mock_replace)

        out_path = tmp_path / "deltas.json"
        res = export_deltas_json(sample_deltas, out_path)
        assert res.is_file()
        assert replaced is True
        data = json.loads(res.read_text(encoding="utf-8"))
        assert len(data) == len(sample_deltas)


class TestPruneOldExports:
    """Tests for export artifact retention and age pruning."""

    def test_prune_old_exports_keep_last_n(self, tmp_path: Path) -> None:
        import os
        import time

        export_dir = tmp_path / "exports"
        export_dir.mkdir(parents=True)
        now = time.time()

        # Create 12 terms (0 to 11) with 3 files each
        created_files: dict[str, list[Path]] = {}
        for i in range(12):
            term = f"term_{i:02d}"
            created_files[term] = []
            for ext in ("json", "csv", "db"):
                f = export_dir / f"courses_{term}.{ext}"
                f.write_text("data", encoding="utf-8")
                # Set mtime: term_11 is newest, term_00 is oldest
                mtime = now - (12 - i) * 100
                os.utime(f, (mtime, mtime))
                created_files[term].append(f)

        pruned = prune_old_exports(export_dir, keep_last_n=10, max_age_days=90)

        # Oldest 2 terms (term_00 and term_01 = 6 files) should be pruned
        assert len(pruned) == 6
        for term in ("term_00", "term_01"):
            for f in created_files[term]:
                assert f in pruned
                assert not f.exists()

        # Remaining 10 terms (term_02 to term_11 = 30 files) should remain
        for i in range(2, 12):
            term = f"term_{i:02d}"
            for f in created_files[term]:
                assert f not in pruned
                assert f.exists()

    def test_prune_old_exports_max_age_days(self, tmp_path: Path) -> None:
        import os
        import time

        export_dir = tmp_path / "exports"
        export_dir.mkdir(parents=True)
        now = time.time()

        fresh_file = export_dir / "courses_2024_1.json"
        fresh_file.write_text("{}", encoding="utf-8")
        os.utime(fresh_file, (now - 10 * 86400, now - 10 * 86400))  # 10 days old

        stale_file = export_dir / "courses_2023_1.json"
        stale_file.write_text("{}", encoding="utf-8")
        os.utime(stale_file, (now - 100 * 86400, now - 100 * 86400))  # 100 days old

        stale_delta = export_dir / "deltas_2023_1.json"
        stale_delta.write_text("[]", encoding="utf-8")
        os.utime(stale_delta, (now - 100 * 86400, now - 100 * 86400))  # 100 days old

        pruned = prune_old_exports(export_dir, keep_last_n=10, max_age_days=90)

        assert fresh_file not in pruned
        assert fresh_file.exists()
        assert stale_file in pruned
        assert not stale_file.exists()
        assert stale_delta in pruned
        assert not stale_delta.exists()

    def test_prune_old_exports_nonexistent_and_unmatched_files(self, tmp_path: Path) -> None:
        assert prune_old_exports(tmp_path / "nonexistent") == []

        export_dir = tmp_path / "exports"
        export_dir.mkdir(parents=True)

        other_file = export_dir / "unrelated.txt"
        other_file.write_text("hello", encoding="utf-8")

        hidden_file = export_dir / ".courses_temp.tmp"
        hidden_file.write_text("tmp", encoding="utf-8")

        pruned = prune_old_exports(export_dir, keep_last_n=1, max_age_days=1)
        assert pruned == []
        assert other_file.exists()
        assert hidden_file.exists()

    def test_prune_old_exports_disabled_by_default(self, tmp_path: Path) -> None:
        export_dir = tmp_path / "exports"
        export_dir.mkdir(parents=True)
        f1 = export_dir / "courses_1985_1986-1.json"
        f1.write_text("{}", encoding="utf-8")
        f2 = export_dir / "courses_2024_2025-1.json"
        f2.write_text("{}", encoding="utf-8")

        # By default keep_last_n is None and max_age_days is None: no pruning
        pruned = prune_old_exports(export_dir)
        assert pruned == []
        assert f1.exists()
        assert f2.exists()


class TestExportAllTerms:
    """Tests for bulk export of all terms."""

    def test_export_all_terms(self, tmp_path: Path, sample_courses: list[Course]) -> None:
        db_file = tmp_path / "test.db"
        db = DatabaseManager(str(db_file))
        db.init_db()
        repo = CourseRepository(db)

        # Seed courses across two terms (including pre-1990)
        c1 = Course(
            term="1985/1986-1",
            department="MATH",
            course_code="MATH 101",
            section="01",
            course_name="Calculus I",
            instructor="Prof. Historical",
            credits=4.0,
            ects=7.0,
            slots=[],
        )
        repo.save_courses_and_slots("1985/1986-1", [c1])
        repo.save_courses_and_slots("2024/2025-1", sample_courses)

        out_dir = tmp_path / "all_exports"
        results = export_all_terms(repo=repo, output_dir=out_dir, format="all")

        assert "1985/1986-1" in results
        assert "2024/2025-1" in results
        assert (out_dir / "courses_1985_1986-1.json").exists()
        assert (out_dir / "courses_1985_1986-1.csv").exists()
        assert (out_dir / "courses_1985_1986-1.db").exists()
        assert (out_dir / "courses_2024_2025-1.json").exists()
        assert (out_dir / "corpus_2024_2025-1.json").exists()

    def test_export_corpus_json_and_sqlite_include_syllabi_and_catalog(
        self, tmp_path: Path, sample_courses: list[Course]
    ) -> None:
        sample_courses[0].desc_url = "https://registration.bogazici.edu.tr/scripts/schedule/coursedescription.asp?course=CMPE150"
        sample_courses[0].syllabus_url = "https://registration.bogazici.edu.tr/scripts/instructor/CMPE15001.PDF"
        sample_courses[0].syllabus_hash = "syl123"
        sample_courses[0].catalog_hash = "cat123"

        syllabi = {
            sample_courses[0].syllabus_url: CourseSyllabus(
                syllabus_url=sample_courses[0].syllabus_url,
                content_type="application/pdf",
                byte_size=12,
                sha256="syl123",
                raw_content=b"%PDF-test",
                extracted_text="Python programming fundamentals",
            )
        }
        catalog = {
            "CMPE150": CatalogDescription(
                course_code="CMPE150",
                display_code="CMPE 150",
                title="Introduction to Computing",
                en_url="https://bogazici.edu.tr/en/pages/lisans-programlari/527",
                en_text="Algorithmic thinking and Python.",
                canonical_text="Algorithmic thinking and Python.",
                content_hash="cat123",
            )
        }

        results = generate_all_exports(
            term="2024/2025-1",
            courses=sample_courses,
            output_dir=tmp_path,
            syllabi_by_url=syllabi,
            catalog_by_code=catalog,
        )
        corpus_data = json.loads(results["corpus"].read_text(encoding="utf-8"))
        assert len(corpus_data) == 2
        assert corpus_data[0]["syllabus_text"] == "Python programming fundamentals"
        assert corpus_data[0]["catalog_text"] == "Algorithmic thinking and Python."
        assert corpus_data[0]["syllabus_hash"] == "syl123"

        conn = sqlite3.connect(str(results["sqlite"]))
        try:
            syl_count = conn.execute("SELECT COUNT(*) FROM course_syllabi").fetchone()[0]
            cat_count = conn.execute("SELECT COUNT(*) FROM course_catalog_descriptions").fetchone()[0]
            assert syl_count == 1
            assert cat_count == 1
        finally:
            conn.close()

    def test_mis251_exports_include_session_type_and_slot_order(self, tmp_path: Path) -> None:
        mis = Course(
            term="2026/2027-1",
            department="MIS",
            course_code="MIS 251",
            section="01",
            course_name="INFORMATION TECHNOLOGY INFRASTRUCTURES",
            instructor="BİLGİN METİN",
            slots=[
                CourseSlot(day="T", hour="8", room="NH 103", session_type=SessionType.CLASS, slot_order=0, slot_title="INFORMATION TECHNOLOGY INFRASTRUCTURES"),
                CourseSlot(day="Th", hour="7", room="HD 301", session_type=SessionType.CLASS, slot_order=1, slot_title="INFORMATION TECHNOLOGY INFRASTRUCTURES"),
                CourseSlot(day="Th", hour="8", room="HD 301", session_type=SessionType.CLASS, slot_order=2, slot_title="INFORMATION TECHNOLOGY INFRASTRUCTURES"),
                CourseSlot(day="T", hour="7", room="BM B4", session_type=SessionType.PS, slot_order=3, slot_title="P.S."),
            ],
        )
        results = generate_all_exports(term="2026/2027-1", courses=[mis], output_dir=tmp_path)

        json_data = json.loads(results["json"].read_text(encoding="utf-8"))
        assert {(s["day"], s["hour"], s["room"], s["session_type"], s["slot_order"]) for s in json_data[0]["slots"]} == {
            ("T", "8", "NH 103", "class", 0),
            ("Th", "7", "HD 301", "class", 1),
            ("Th", "8", "HD 301", "class", 2),
            ("T", "7", "BM B4", "ps", 3),
        }

        corpus_data = json.loads(results["corpus"].read_text(encoding="utf-8"))
        assert any(s["session_type"] == "ps" and s["room"] == "BM B4" and s["slot_order"] == 3 for s in corpus_data[0]["slots"])

        with open(results["csv"], encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        assert [(r["room"], r["session_type"], r["slot_order"]) for r in rows] == [
            ("NH 103", "class", "0"),
            ("HD 301", "class", "1"),
            ("HD 301", "class", "2"),
            ("BM B4", "ps", "3"),
        ]

        conn = sqlite3.connect(str(results["sqlite"]))
        try:
            db_rows = conn.execute(
                "SELECT day, hour, room, session_type, slot_order FROM course_slots ORDER BY slot_order ASC"
            ).fetchall()
            assert db_rows == [
                ("T", "8", "NH 103", "class", 0),
                ("Th", "7", "HD 301", "class", 1),
                ("Th", "8", "HD 301", "class", 2),
                ("T", "7", "BM B4", "ps", 3),
            ]
        finally:
            conn.close()


