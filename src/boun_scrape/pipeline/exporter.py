"""Data export utilities for producing JSON, CSV, SQLite, and delta artifacts."""

import csv
import json
import logging
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boun_scrape.domain.events import CourseDeltaEvent
from boun_scrape.domain.models import CatalogDescription, Course, CourseSyllabus, _slot_sort_key
from boun_scrape.pipeline.delta import course_slot_to_dict, course_to_dict
from boun_scrape.scraper.parser import normalize_course_code
from boun_scrape.storage.database import DatabaseManager
from boun_scrape.storage.repository import CourseRepository

logger = logging.getLogger(__name__)


def _tmp_path_for(path: Path) -> Path:
    """Reserve a unique temp path in the same directory as `path` (same filesystem, atomic rename)."""
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    return Path(name)

CSV_FIELDNAMES = [
    "term",
    "department",
    "course_code",
    "section",
    "course_name",
    "instructor",
    "credits",
    "ects",
    "delivery_method",
    "exam_location",
    "exam_date",
    "sl",
    "required_for",
    "departments",
    "day",
    "hour",
    "room",
    "session_type",
    "slot_order",
    "slot_title",
    "slot_instructor",
]


def _sanitize_term(term: str) -> str:
    """Convert an academic term into a filesystem-safe string identifier."""
    return term.replace("/", "_").replace("\\", "_").replace(" ", "_").strip()


def export_courses_json(courses: list[Course], output_path: str | Path) -> Path:
    """Export course catalog with nested session slots to a structured JSON file.

    Args:
        courses: List of Course domain objects.
        output_path: Target file path.

    Returns:
        Resolved Path to the created JSON file.
    """
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    data = [course_to_dict(c) for c in courses]
    content = json.dumps(data, indent=2, ensure_ascii=False)

    tmp_path = _tmp_path_for(path)
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def export_courses_csv(courses: list[Course], output_path: str | Path) -> Path:
    """Export flattened course sessions to CSV matching legacy schema for 100% compatibility.

    Args:
        courses: List of Course domain objects.
        output_path: Target file path.

    Returns:
        Resolved Path to the created CSV file.
    """
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = _tmp_path_for(path)
    try:
        _write_courses_csv(tmp_path, courses)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv_cell(val: Any) -> Any:
    """Escape potential formula injection prefixes in CSV cells (CWE-1236)."""
    if isinstance(val, str) and val.startswith(_FORMULA_PREFIXES):
        return f"'{val}"
    return val


def _write_courses_csv(path: Path, courses: list[Course]) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()

        for course in courses:
            base_row = {
                "term": course.term,
                "department": course.department,
                "course_code": course.course_code,
                "section": course.section,
                "course_name": course.course_name,
                "instructor": course.instructor,
                "credits": course.credits,
                "ects": course.ects,
                "delivery_method": course.delivery_method,
                "exam_location": course.exam_location,
                "exam_date": course.exam_date,
                "sl": course.sl,
                "required_for": course.required_for,
                "departments": course.departments,
            }

            if not course.slots:
                row = base_row.copy()
                row.update(
                    {
                        "day": "",
                        "hour": "",
                        "room": "",
                        "session_type": "",
                        "slot_order": "",
                        "slot_title": "",
                        "slot_instructor": "",
                    }
                )
                writer.writerow({k: _sanitize_csv_cell(v) for k, v in row.items()})
                continue

            for slot in course.slots:
                row = base_row.copy()
                row.update(
                    {
                        "day": slot.day,
                        "hour": slot.hour,
                        "room": slot.room,
                        "session_type": slot.session_type.value,
                        "slot_order": slot.slot_order,
                        "slot_title": slot.slot_title or "",
                        "slot_instructor": slot.instructor or "",
                    }
                )
                writer.writerow({k: _sanitize_csv_cell(v) for k, v in row.items()})


def export_courses_sqlite(
    term: str,
    courses: list[Course],
    output_path: str | Path,
    *,
    syllabi: list[CourseSyllabus] | None = None,
    catalog_descriptions: list[CatalogDescription] | None = None,
) -> Path:
    """Export courses and session slots into a standalone SQLite database artifact.

    Args:
        term: Academic term string.
        courses: List of Course domain objects.
        output_path: Target file path for the SQLite database.
        syllabi: Optional list of CourseSyllabus records to embed.
        catalog_descriptions: Optional list of CatalogDescription records to embed.

    Returns:
        Resolved Path to the created SQLite database file.
    """
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = _tmp_path_for(path)
    tmp_path.unlink()  # DatabaseManager creates the file itself; start from a clean slot
    try:
        db_manager = DatabaseManager(str(tmp_path))
        db_manager.init_db()

        repo = CourseRepository(db_manager)
        repo.save_courses_and_slots(term=term, courses=courses)
        if syllabi:
            repo.save_syllabi(syllabi)
        if catalog_descriptions:
            repo.save_catalog_descriptions(catalog_descriptions)

        # Force WAL contents back into the main file and switch journal mode to
        # DELETE so read-only opens (mode=ro) in read-only directories succeed
        # without requiring -wal/-shm sidecar creation.
        checkpoint_conn = sqlite3.connect(str(tmp_path))
        try:
            checkpoint_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            checkpoint_conn.execute("PRAGMA journal_mode = DELETE;")
        finally:
            checkpoint_conn.close()

        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    finally:
        for sidecar_suffix in ("-wal", "-shm"):
            Path(f"{tmp_path}{sidecar_suffix}").unlink(missing_ok=True)
    return path


def export_deltas_json(
    deltas: list[CourseDeltaEvent], output_path: str | Path
) -> Path:
    """Export detected course change delta events to a structured JSON file.

    Args:
        deltas: List of CourseDeltaEvent objects.
        output_path: Target file path.

    Returns:
        Resolved Path to the created JSON file.
    """
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    delta_dicts = [
        {
            "change_type": d.change_type.value if hasattr(d.change_type, "value") else str(d.change_type),
            "term": d.term,
            "department": d.department,
            "course_code": d.course_code,
            "section": d.section,
            "timestamp": d.timestamp,
            "old_value": d.old_value,
            "new_value": d.new_value,
            "details": d.details,
        }
        for d in deltas
    ]

    content = json.dumps(delta_dicts, indent=2, ensure_ascii=False)
    tmp_path = _tmp_path_for(path)
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def export_corpus_json(
    courses: list[Course],
    output_path: str | Path,
    *,
    syllabi_by_url: dict[str, CourseSyllabus] | None = None,
    catalog_by_code: dict[str, CatalogDescription] | None = None,
) -> Path:
    """Export clean, ready-to-index course + syllabus + catalog corpus JSON for boun-archive."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    syllabi_map = syllabi_by_url or {}
    catalog_map = catalog_by_code or {}

    records: list[dict[str, Any]] = []
    for course in courses:
        syl = syllabi_map.get(course.syllabus_url) if course.syllabus_url else None
        cat = catalog_map.get(normalize_course_code(course.course_code))
        slots = sorted(
            [course_slot_to_dict(s) for s in course.slots],
            key=_slot_sort_key,
        )
        records.append(
            {
                "id": course.id,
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
                "syllabus_hash": course.syllabus_hash or (syl.sha256 if syl else ""),
                "syllabus_content_type": syl.content_type if syl else "",
                "syllabus_text": syl.extracted_text if syl else "",
                "catalog_en_url": cat.en_url if cat else "",
                "catalog_tr_url": cat.tr_url if cat else "",
                "catalog_en_text": cat.en_text if cat else "",
                "catalog_tr_text": cat.tr_text if cat else "",
                "catalog_text": cat.canonical_text if cat else "",
                "catalog_hash": course.catalog_hash or (cat.content_hash if cat else ""),
                "slots": slots,
            }
        )

    content = json.dumps(records, indent=2, ensure_ascii=False)
    tmp_path = _tmp_path_for(path)
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def generate_all_exports(
    term: str,
    courses: list[Course],
    deltas: list[CourseDeltaEvent] | None = None,
    output_dir: str | Path = "exports",
    *,
    syllabi_by_url: dict[str, CourseSyllabus] | None = None,
    catalog_by_code: dict[str, CatalogDescription] | None = None,
    raw_syllabi_loader: Callable[[list[str]], dict[str, CourseSyllabus]] | None = None,
) -> dict[str, Path]:
    """Generate all standard export artifacts (JSON, CSV, SQLite, Corpus, and optional Deltas)."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_term = _sanitize_term(term)

    syl_urls = list(dict.fromkeys(c.syllabus_url for c in courses if c.syllabus_url))
    matched_codes = {normalize_course_code(c.course_code) for c in courses}
    matched_catalog = (
        [cat for code, cat in catalog_by_code.items() if code in matched_codes]
        if catalog_by_code
        else None
    )

    results: dict[str, Path] = {
        "json": export_courses_json(courses, out_dir / f"courses_{safe_term}.json"),
        "csv": export_courses_csv(courses, out_dir / f"courses_{safe_term}.csv"),
        "corpus": export_corpus_json(
            courses,
            out_dir / f"corpus_{safe_term}.json",
            syllabi_by_url=syllabi_by_url,
            catalog_by_code=catalog_by_code,
        ),
    }

    if raw_syllabi_loader is not None and syl_urls:
        sqlite_syllabi_map = raw_syllabi_loader(syl_urls)
        matched_syllabi: list[CourseSyllabus] | None = list(sqlite_syllabi_map.values())
    elif syllabi_by_url:
        syl_url_set = set(syl_urls)
        matched_syllabi = [s for url, s in syllabi_by_url.items() if url in syl_url_set]
    else:
        matched_syllabi = None

    results["sqlite"] = export_courses_sqlite(
        term,
        courses,
        out_dir / f"courses_{safe_term}.db",
        syllabi=matched_syllabi,
        catalog_descriptions=matched_catalog,
    )

    if deltas is not None:
        results["deltas"] = export_deltas_json(
            deltas, out_dir / f"deltas_{safe_term}.json"
        )

    return results


def _extract_export_term_name(filename: str) -> str | None:
    """Extract sanitized term identifier from an export filename."""
    for prefix in ("courses_", "deltas_", "corpus_"):
        if filename.startswith(prefix) and "." in filename[len(prefix) :]:
            return filename[len(prefix) :].rpartition(".")[0]
    return None


def _collect_export_files_by_term(
    out_path: Path,
) -> tuple[dict[str, list[Path]], dict[str, float], dict[Path, float]]:
    """Index existing export files grouped by term along with modification times."""
    term_files: dict[str, list[Path]] = {}
    term_latest_mtime: dict[str, float] = {}
    file_mtimes: dict[Path, float] = {}

    for entry in out_path.iterdir():
        if not entry.is_file() or entry.name.startswith("."):
            continue
        term = _extract_export_term_name(entry.name)
        if not term:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            mtime = 0.0
        term_files.setdefault(term, []).append(entry)
        term_latest_mtime[term] = max(term_latest_mtime.get(term, 0.0), mtime)
        file_mtimes[entry] = mtime

    return term_files, term_latest_mtime, file_mtimes


def prune_old_exports(
    output_dir: Path | str,
    keep_last_n: int | None = None,
    max_age_days: int | None = None,
) -> list[Path]:
    """Clean up export artifacts beyond keep_last_n newest terms or older than max_age_days."""
    out_path = Path(output_dir)
    if not out_path.is_dir():
        return []
    keep_enabled = keep_last_n is not None and keep_last_n > 0
    age_enabled = max_age_days is not None and max_age_days > 0
    if not keep_enabled and not age_enabled:
        return []

    term_files, term_latest_mtime, file_mtimes = _collect_export_files_by_term(out_path)
    kept_terms: set[str] | None = None
    if keep_enabled and keep_last_n is not None:
        sorted_terms = sorted(
            term_files.keys(),
            key=lambda t: (term_latest_mtime.get(t, 0.0), t),
            reverse=True,
        )
        kept_terms = set(sorted_terms[:keep_last_n])

    now = time.time()
    max_age_seconds = (max_age_days * 86400.0) if (age_enabled and max_age_days is not None) else None
    pruned: list[Path] = []
    for term, files in term_files.items():
        is_beyond_n = (term not in kept_terms) if kept_terms is not None else False
        for f in files:
            is_too_old = (
                (now - file_mtimes.get(f, 0.0)) > max_age_seconds
                if max_age_seconds is not None
                else False
            )
            if is_beyond_n or is_too_old:
                try:
                    f.unlink(missing_ok=True)
                    pruned.append(f)
                except OSError as exc:
                    logger.warning("Failed to prune export file %s: %s", f, exc)
    return pruned


_SUPPORTED_EXPORT_FORMATS = ("json", "csv", "sqlite", "db", "corpus", "all")


def _write_term_artifacts(
    *,
    term: str,
    courses: list[Any],
    out_path: Path,
    fmt: str,
    syllabi_by_url: dict[str, CourseSyllabus],
    catalog_by_code: dict[str, CatalogDescription],
) -> dict[str, Path]:
    """Generate requested export artifact(s) for a single term."""
    safe_term = _sanitize_term(term)
    if fmt == "json":
        return {"json": export_courses_json(courses, out_path / f"courses_{safe_term}.json")}
    if fmt == "csv":
        return {"csv": export_courses_csv(courses, out_path / f"courses_{safe_term}.csv")}
    if fmt == "corpus":
        return {
            "corpus": export_corpus_json(
                courses,
                out_path / f"corpus_{safe_term}.json",
                syllabi_by_url=syllabi_by_url,
                catalog_by_code=catalog_by_code,
            )
        }
    if fmt in ("sqlite", "db"):
        syl_urls = {c.syllabus_url for c in courses if c.syllabus_url}
        matched_codes = {normalize_course_code(c.course_code) for c in courses}
        return {
            "sqlite": export_courses_sqlite(
                term,
                courses,
                out_path / f"courses_{safe_term}.db",
                syllabi=[s for u, s in syllabi_by_url.items() if u in syl_urls],
                catalog_descriptions=[cat for c, cat in catalog_by_code.items() if c in matched_codes],
            )
        }
    if fmt == "all":
        return generate_all_exports(
            term=term,
            courses=courses,
            output_dir=out_path,
            syllabi_by_url=syllabi_by_url,
            catalog_by_code=catalog_by_code,
        )
    raise ValueError(
        f"Invalid format '{fmt}'. Supported formats: json, csv, sqlite, corpus, all"
    )


def export_single_term(
    repo: CourseRepository,
    term: str,
    output_dir: str | Path = "exports",
    format: str = "all",
) -> dict[str, Path]:
    """Export one academic term using persisted syllabi & catalog descriptions."""
    fmt = format.lower().strip()
    if fmt not in _SUPPORTED_EXPORT_FORMATS:
        raise ValueError(
            f"Invalid format '{format}'. Supported formats: json, csv, sqlite, corpus, all"
        )
    courses = repo.get_courses_by_term(term)
    if not courses:
        return {}

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    need_content = fmt in ("corpus", "sqlite", "db", "all")
    syl_urls = list({c.syllabus_url for c in courses if c.syllabus_url}) if need_content else []
    need_raw = fmt in ("sqlite", "db", "all")
    syllabi_by_url = (
        repo.get_syllabi_by_urls(syl_urls, include_raw_bytes=need_raw)
        if syl_urls
        else {}
    )
    catalog_by_code = repo.get_catalog_descriptions() if need_content else {}
    return _write_term_artifacts(
        term=term,
        courses=courses,
        out_path=out_path,
        fmt=fmt,
        syllabi_by_url=syllabi_by_url,
        catalog_by_code=catalog_by_code,
    )


def export_all_terms(
    repo: CourseRepository,
    output_dir: str | Path = "exports",
    format: str = "all",
) -> dict[str, dict[str, Path]]:
    """Export all academic terms that have courses in the repository into structured artifacts."""
    fmt = format.lower().strip()
    if fmt not in _SUPPORTED_EXPORT_FORMATS:
        raise ValueError(
            f"Invalid format '{format}'. Supported formats: json, csv, sqlite, corpus, all"
        )

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    with repo.db.connection() as conn:
        rows = conn.execute("SELECT DISTINCT term FROM courses ORDER BY term ASC").fetchall()
        terms = [r[0] for r in rows if r[0]]

    need_content = fmt in ("corpus", "sqlite", "db", "all")
    need_raw = fmt in ("sqlite", "db", "all")
    catalog_by_code = repo.get_catalog_descriptions() if need_content else {}

    exported_terms: dict[str, dict[str, Path]] = {}
    for term in terms:
        courses = repo.get_courses_by_term(term)
        if not courses:
            continue
        syl_urls = list({c.syllabus_url for c in courses if c.syllabus_url}) if need_content else []
        syllabi_by_url = (
            repo.get_syllabi_by_urls(syl_urls, include_raw_bytes=need_raw)
            if syl_urls
            else {}
        )
        exported_terms[term] = _write_term_artifacts(
            term=term,
            courses=courses,
            out_path=out_path,
            fmt=fmt,
            syllabi_by_url=syllabi_by_url,
            catalog_by_code=catalog_by_code,
        )

    return exported_terms

