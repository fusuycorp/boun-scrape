"""Pure HTML parsers for terms, departments, schedules, and quota pages."""

import re
import urllib.parse
from bs4 import BeautifulSoup, Comment, SoupStrainer, Tag

from boun_scrape.domain.models import Course, CourseSlot, Department, QuotaRecord, SessionType
from boun_scrape.scraper.slot_tokenizer import (
    build_slots,
    classify_session_type,
    tr_ascii_fold,
)


def _parse_float(val: str | None) -> float:
    """Safely parse a string value to float."""
    if not val:
        return 0.0
    cleaned = val.strip().replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def extract_viewstate_and_semesters(html: str) -> tuple[dict[str, str], list[str]]:
    """Extract ASP.NET ViewState tokens and available semester codes from semester HTML page.

    Returns a tuple of (viewstate_dict, semesters_list).
    """
    if not html:
        return {}, []

    soup = BeautifulSoup(html, "html.parser")

    vs_node = soup.find("input", {"id": "__VIEWSTATE"}) or soup.find(
        "input", {"name": "__VIEWSTATE"}
    )
    gen_node = soup.find("input", {"id": "__VIEWSTATEGENERATOR"}) or soup.find(
        "input", {"name": "__VIEWSTATEGENERATOR"}
    )
    val_node = soup.find("input", {"id": "__EVENTVALIDATION"}) or soup.find(
        "input", {"name": "__EVENTVALIDATION"}
    )

    viewstate_dict: dict[str, str] = {
        "__VIEWSTATE": vs_node.get("value", "") if isinstance(vs_node, Tag) else "",
        "__VIEWSTATEGENERATOR": (
            gen_node.get("value", "") if isinstance(gen_node, Tag) else ""
        ),
        "__EVENTVALIDATION": (
            val_node.get("value", "") if isinstance(val_node, Tag) else ""
        ),
    }

    # Extract semesters dropdown options
    select_node = soup.find("select", id=lambda x: x and "ddlSemester" in x)
    if not select_node:
        select_node = soup.find("select", attrs={"name": lambda x: x and "ddlSemester" in x})

    semesters: list[str] = []
    if isinstance(select_node, Tag):
        for opt in select_node.find_all("option"):
            val = opt.get("value", "").strip()
            if val:
                semesters.append(val)

    return viewstate_dict, semesters


def parse_departments_from_html(html: str) -> list[Department]:
    """Parse list of departments from semester schedule index HTML."""
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", class_="table-bordered") or soup

    departments: list[Department] = []
    seen: set[tuple[str, str | None]] = set()

    for a in table.find_all("a", href=True):
        href = a["href"]
        if "/scripts/sch.asp?" not in href:
            continue

        parsed = urllib.parse.urlparse(href)
        query = urllib.parse.parse_qs(parsed.query)

        kisaadi = query.get("kisaadi", [""])[0].strip()
        bolum = query.get("bolum", [None])[0]
        if bolum is not None:
            bolum = bolum.strip()
        name = a.get_text(strip=True)

        key = (kisaadi, bolum)
        if key in seen:
            continue
        seen.add(key)

        departments.append(
            Department(
                code=kisaadi,
                name=name,
                bolum=bolum,
                url=href,
            )
        )

    return departments


def _tr_ascii_fold(text: str) -> str:
    """Fold Turkish and English strings consistently into ASCII-safe lowercase."""
    return tr_ascii_fold(text)


_DEFAULT_COLUMN_MAP: dict[str, int] = {
    "code_sec": 0,
    "desc": 1,
    "name": 2,
    "credits": 3,
    "ects": 4,
    "instructor": 5,
    "days": 6,
    "hours": 7,
    "delivery": 8,
    "exam_loc": 9,
    "rooms": 10,
    "exam_date": 11,
    "sl": 12,
    "req_dept": 13,
    "other_depts": 14,
}

_EXACT_HEADER_RULES: tuple[tuple[str, frozenset[str]], ...] = (
    ("code_sec", frozenset({"code.sec", "codesec", "code", "derskodu"})),
    ("desc", frozenset({"desc.", "desc", "description", "aciklama", "dersaciklamasi"})),
    ("name", frozenset({"name", "dersadi", "coursename", "title"})),
    ("credits", frozenset({"cr.", "cr", "credit", "kredi"})),
    ("ects", frozenset({"ects", "akts"})),
    ("days", frozenset({"days", "gun", "gunler"})),
    ("hours", frozenset({"hours", "saat", "saatler"})),
    ("sl", frozenset({"s.l.", "sl.", "sl", "kontenjan"})),
)

_SUBSTR_HEADER_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("instructor", ("instr", "ogretim")),
    ("delivery", ("delivery", "ogretimturu")),
    ("exam_loc", ("examloc", "finalexamlocation", "sinavyeri")),
    ("rooms", ("room", "derslik")),
    ("exam_date", ("exam", "sinav", "examdate")),
    ("req_dept", ("req", "required")),
    ("other_depts", ("dept", "department", "bolum")),
)


def _match_header_field(clean_h: str) -> str | None:
    """Match a cleaned header token against exact and substring column rules."""
    for field_name, aliases in _EXACT_HEADER_RULES:
        if clean_h in aliases:
            return field_name
    for field_name, needles in _SUBSTR_HEADER_RULES:
        if any(needle in clean_h for needle in needles):
            return field_name
    return None


def _build_column_index_map(soup: BeautifulSoup) -> dict[str, int]:
    """Map semantic field names to column indices dynamically from table header."""
    title_tr = soup.find("tr", class_="schtitle") or soup.find(
        "tr", class_=lambda c: bool(c and "title" in str(c).lower())
    )
    if not title_tr:
        return dict(_DEFAULT_COLUMN_MAP)

    headers = [_tr_ascii_fold(td.get_text(strip=True)) for td in title_tr.find_all(["td", "th"])]
    col_map: dict[str, int] = {}

    for idx, h in enumerate(headers):
        clean_h = re.sub(r"[^a-z0-9\.]", "", h)
        matched = _match_header_field(clean_h)
        if matched and matched not in col_map:
            col_map[matched] = idx

    used_indices = set(col_map.values())
    for key, def_idx in _DEFAULT_COLUMN_MAP.items():
        if key not in col_map and def_idx not in used_indices:
            col_map[key] = def_idx
            used_indices.add(def_idx)

    return col_map


def _get_cell_text(tds: list[Tag], col_idx: int | None, default: str = "", separator: str = "") -> str:
    """Safely get text from a td tag at index."""
    if col_idx is None or col_idx >= len(tds):
        return default
    if separator:
        return tds[col_idx].get_text(separator, strip=True)
    return tds[col_idx].get_text(strip=True)


def _extract_delimited_cell(tds: list[Tag], col_idx: int | None, br_replacement: str) -> str:
    """Extract cell text preserving literal delimiters while converting <br> tags without duplicating separators."""
    if col_idx is None or col_idx >= len(tds):
        return ""
    parts: list[str] = []
    for node in tds[col_idx].descendants:
        if isinstance(node, Comment):
            continue
        if isinstance(node, Tag):
            if node.name == "br":
                parts.append(br_replacement)
        else:
            text = str(node).replace("\xa0", " ")
            if text:
                parts.append(text)
    return "".join(parts).strip()


_WINDOW_OPEN_RE = re.compile(r"""window\.open\(\s*["']([^"']+)["']""", re.IGNORECASE)
_BARE_SECTION_ENTITY_RE = re.compile(r"&(section=)", re.IGNORECASE)
_CORRUPTED_SECTION_RE = re.compile(r"(?:\u00a7|%c2%a7|%a7)ion=", re.IGNORECASE)


def normalize_desc_url(url: str | None) -> str:
    """Repair HTML5 legacy-entity corruption (`&section=` -> `§ion=`) in OBIKAS desc URLs."""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    return _CORRUPTED_SECTION_RE.sub("&section=", cleaned)


def _extract_desc_url(tds: list[Tag], col_idx: int | None) -> str:
    """Extract course description popup URL from the Desc. table cell."""
    if col_idx is None or col_idx >= len(tds):
        return ""
    cell = tds[col_idx]
    for a in cell.find_all("a"):
        onclick = str(a.get("onclick") or "")
        match = _WINDOW_OPEN_RE.search(onclick)
        if match:
            return normalize_desc_url(match.group(1))
        href = str(a.get("href") or "").strip()
        if href and href != "#" and not href.lower().startswith("javascript:"):
            return normalize_desc_url(href)
    return ""


def _merge_duplicate_section_row(
    existing: Course,
    slots: list[CourseSlot],
    desc_url: str,
    instructor: str,
) -> None:
    """Merge duplicate section schedule rows into the primary Course instance."""
    existing.slots.extend(slots)
    if not existing.desc_url and desc_url:
        existing.desc_url = desc_url
    if not instructor:
        return
    existing_insts = [s.strip() for s in (existing.instructor or "").split(",") if s.strip()]
    for inst in (s.strip() for s in instructor.split(",") if s.strip()):
        if inst not in existing_insts:
            existing_insts.append(inst)
    existing.instructor = ", ".join(existing_insts) if existing_insts else ""
    existing.instructors = list(existing_insts)


def parse_schedules_from_html(
    html: str, term: str, department_code: str
) -> list[Course]:
    """Parse schedule table rows into Course models with associated slots."""
    if not html:
        return []

    safe_html = _BARE_SECTION_ENTITY_RE.sub(r"&amp;\1", html)
    soup = BeautifulSoup(safe_html, "html.parser", parse_only=SoupStrainer("tr"))
    courses: list[Course] = []
    courses_by_key: dict[tuple[str, str], Course] = {}
    last_key: tuple[str, str] | None = None
    col_map = _build_column_index_map(soup)

    for tr in soup.find_all("tr", class_=["schtd", "schtd2"]):
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 10:
            continue

        code_sec = _get_cell_text(tds, col_map.get("code_sec"))
        slot_title = _get_cell_text(tds, col_map.get("name"))
        instructor = ", ".join(
            part.strip()
            for part in _extract_delimited_cell(tds, col_map.get("instructor"), ", ").split(",")
            if part.strip()
        )
        days_str = _get_cell_text(tds, col_map.get("days"))
        hours_str = _get_cell_text(tds, col_map.get("hours"))
        rooms_idx = col_map.get("rooms")
        room_cell = tds[rooms_idx] if rooms_idx is not None and rooms_idx < len(tds) else None
        is_continuation = not code_sec
        session_type = classify_session_type(slot_title, is_continuation=is_continuation)
        slots = build_slots(
            day_str=days_str,
            hour_str=hours_str,
            room_cell=room_cell,
            slot_title=slot_title or None,
            instructor=instructor or None,
            session_type=session_type,
        )

        if is_continuation:
            if last_key is not None and last_key in courses_by_key:
                courses_by_key[last_key].slots.extend(slots)
            continue

        desc_url = _extract_desc_url(tds, col_map.get("desc"))
        course_code, section = (code_sec.rsplit(".", 1) if "." in code_sec else (code_sec, ""))
        course_code, section = course_code.strip(), section.strip()
        key = (course_code, section)

        if key in courses_by_key:
            _merge_duplicate_section_row(courses_by_key[key], slots, desc_url, instructor)
            last_key = key
            continue

        inst_list = [s.strip() for s in instructor.split(",") if s.strip()] if instructor else []
        course = Course(
            term=term,
            department=department_code,
            course_code=course_code,
            section=section,
            course_name=slot_title,
            instructor=instructor,
            instructors=inst_list,
            credits=_parse_float(_get_cell_text(tds, col_map.get("credits"))),
            ects=_parse_float(_get_cell_text(tds, col_map.get("ects"))),
            delivery_method=_get_cell_text(tds, col_map.get("delivery")),
            exam_location=_get_cell_text(tds, col_map.get("exam_loc")),
            exam_date=_get_cell_text(tds, col_map.get("exam_date")),
            sl=_get_cell_text(tds, col_map.get("sl")),
            required_for=_get_cell_text(tds, col_map.get("req_dept")),
            departments=_get_cell_text(tds, col_map.get("other_depts")),
            slots=slots,
            raw_code=code_sec,
            desc_url=desc_url,
        )
        courses.append(course)
        courses_by_key[key] = course
        last_key = key

    for course in courses:
        for idx, slot in enumerate(course.slots):
            slot.slot_order = idx
        forward_fill_course_rooms(course)

    return courses


def _is_same_session_block(title_a: str | None, title_b: str | None) -> bool:
    """Check if two session titles belong to the same session block (e.g. lecture or lab)."""
    t_a = _tr_ascii_fold(title_a or "").strip()
    t_b = _tr_ascii_fold(title_b or "").strip()
    if not t_a or not t_b:
        return True
    return t_a == t_b


def _forward_fill_day_slots(day_slots: list[CourseSlot]) -> None:
    """Forward-fill contiguous blank rooms within one weekday's slots."""
    numeric_slots = [
        (int(slot.hour.strip()), slot)
        for slot in day_slots
        if (slot.hour or "").strip().isdigit()
    ]
    if len(numeric_slots) < 2:
        return
    numeric_slots.sort(key=lambda x: x[0])

    prev_hour: int | None = None
    prev_room = ""
    prev_title: str | None = None

    for hr, slot in numeric_slots:
        curr_room = (slot.room or "").strip()
        if curr_room.upper() == "N/A":
            curr_room = ""
        curr_title = (slot.slot_title or "").strip() or None

        should_fill = (
            not curr_room
            and bool(prev_room)
            and prev_hour is not None
            and hr == prev_hour + 1
            and _is_same_session_block(prev_title, curr_title)
        )
        if should_fill:
            slot.room = prev_room
            if curr_title is not None:
                prev_title = curr_title
        elif curr_room and curr_room.upper() not in ("N/A", "TBA"):
            prev_room = curr_room
            prev_title = curr_title
        else:
            prev_room = ""
            prev_title = curr_title

        prev_hour = hr


def forward_fill_course_slots(slots: list[CourseSlot]) -> list[CourseSlot]:
    """Forward-fill blank room values across contiguous hours strictly within (day, session_type)."""
    if not slots:
        return slots

    slots_by_group: dict[tuple[str, SessionType], list[CourseSlot]] = {}
    for slot in slots:
        if slot.day and slot.day.upper() != "TBA":
            slots_by_group.setdefault((slot.day, slot.session_type), []).append(slot)

    for group_slots in slots_by_group.values():
        _forward_fill_day_slots(group_slots)

    return slots


def forward_fill_course_rooms(course: Course) -> Course:
    """Forward-fill blank room values across contiguous hours for all slots of a course."""
    forward_fill_course_slots(course.slots)
    return course


def parse_quota_from_html(html: str) -> list[QuotaRecord]:
    """Parse quota capacity and enrollment rows from quotasearch HTML response."""
    if not html:
        return []

    safe_html = _BARE_SECTION_ENTITY_RE.sub(r"&amp;\1", html)
    soup = BeautifulSoup(safe_html, "html.parser", parse_only=SoupStrainer("tr"))
    rows = soup.find_all("tr", class_=["schtd", "schtd2"])
    if not rows:
        return []

    quota_records: list[QuotaRecord] = []
    for tr in rows:
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 4:
            continue

        dept = tds[0].get_text(strip=True)
        status = tds[1].get_text(strip=True)
        quota_val = tds[2].get_text(strip=True)
        current_val = tds[3].get_text(strip=True)

        status_lower = status.lower()
        quota_lower = quota_val.lower()

        is_consent = "consent" in quota_lower or "consent" in status_lower
        is_unlimited = "unlimited" in quota_lower or "unlimited" in status_lower

        quota_numeric: int | None = None
        current_numeric: int | None = None

        m_quota = re.search(r"\d+", quota_val)
        if m_quota:
            quota_numeric = int(m_quota.group())
        m_curr = re.search(r"\d+", current_val)
        if m_curr:
            current_numeric = int(m_curr.group())

        available: int | None = None
        if (
            quota_numeric is not None
            and current_numeric is not None
            and not is_consent
            and not is_unlimited
        ):
            available = quota_numeric - current_numeric

        quota_records.append(
            QuotaRecord(
                department=dept,
                status=status,
                quota=quota_val,
                current=current_val,
                quota_numeric=quota_numeric,
                current_numeric=current_numeric,
                is_consent=is_consent,
                is_unlimited=is_unlimited,
                available=available,
            )
        )

    return quota_records


_COURSE_CODE_HEAD_RE = re.compile(
    r"^([A-ZÇĞİÖŞÜ]{2,8}\s*(?:\d{3}[A-Z]?|\d{2}[A-Z]))\b(.*)$"
)


def normalize_course_code(code: str) -> str:
    """Normalize a Boğaziçi course code (e.g. 'CHEM 101' -> 'CHEM101')."""
    return re.sub(r"\s+", "", code or "").strip().upper()


def parse_course_description_page(html: str) -> tuple[str, str]:
    """Parse intermediate coursedescription.asp HTML into (description_link_url, syllabus_url)."""
    if not html:
        return "", ""

    soup = BeautifulSoup(html, "html.parser")
    description_link_url = ""
    syllabus_url = ""

    for a in soup.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if not href or href == "#" or href.lower().startswith("javascript:"):
            continue
        text_folded = _tr_ascii_fold(a.get_text(" ", strip=True))
        href_folded = _tr_ascii_fold(href)

        if not syllabus_url and (
            "syllabus" in text_folded
            or "izlence" in text_folded
            or "/coursedescriptions/" in href_folded
            or href_folded.endswith((".pdf", ".doc", ".docx"))
        ):
            syllabus_url = href
            continue

        if not description_link_url and (
            "course description" in text_folded
            or "ders tanim" in text_folded
            or "ders aciklama" in text_folded
            or "lisans_katalogu" in href_folded
            or "catalogue" in href_folded
            or "katalog" in href_folded
        ):
            description_link_url = href

    return description_link_url, syllabus_url


def parse_catalog_index(
    html: str, base_url: str = "https://bogazici.edu.tr"
) -> list[tuple[str, str]]:
    """Parse department/program links from a Boğaziçi catalog index page."""
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    anchors = soup.select(".site-map-list-content2 a[href]")
    if not anchors:
        anchors = [
            a
            for a in soup.find_all("a", href=True)
            if "/pages/" in str(a.get("href") or "")
        ]

    seen_urls: set[str] = set()
    results: list[tuple[str, str]] = []
    for a in anchors:
        href = str(a.get("href") or "").strip()
        if not href or href.startswith("#") or href.lower().startswith("javascript:"):
            continue
        abs_url = urllib.parse.urljoin(base_url, href)
        if abs_url in seen_urls:
            continue
        seen_urls.add(abs_url)
        label = a.get_text(" ", strip=True)
        results.append((label, abs_url))

    return results


def _split_catalog_entry_title(first_line: str) -> tuple[str, str, str]:
    """Extract (normalized_code, display_code, title) from a catalog entry's leading line."""
    match = _COURSE_CODE_HEAD_RE.match(first_line.strip())
    if not match:
        return "", "", ""
    raw_code = re.sub(r"\s+", " ", match.group(1)).strip().upper()
    norm_code = normalize_course_code(raw_code)
    rest = match.group(2).strip()
    # Strip trailing credit/ECTS suffix like '(3+1+0) 3 ECTS 6' when deriving title
    title = re.split(r"\(\s*\d+\s*\+\s*\d+\s*\+\s*\d+\s*\)", rest, maxsplit=1)[0].strip()
    return norm_code, raw_code, title


_CATALOG_HEADER_KEYWORDS = (
    "course description",
    "ders tanim",
    "ders aciklama",
    "ders icerik",
)


def _find_accordion_header_text(acc: Tag) -> str:
    """Locate accordion header text while ignoring empty icon divs or body wrappers."""
    for tag in acc.find_all(["a", "button", "h1", "h2", "h3", "h4", "h5", "h6"]):
        txt = _tr_ascii_fold(tag.get_text(" ", strip=True))
        if txt:
            return txt
    for div in acc.find_all("div"):
        classes = " ".join(div.get("class") or []).lower()
        if "accordion-text" in classes:
            continue
        txt = _tr_ascii_fold(div.get_text(" ", strip=True))
        if txt:
            return txt
    return ""


def _extract_accordion_blocks(acc: Tag) -> list[str]:
    """Extract cleaned paragraph or raw text blocks from a course description accordion."""
    body = acc.find("div", class_="accordion-text") or acc
    for comment in body.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    paragraphs = body.find_all("p")
    if paragraphs:
        blocks = []
        for p in paragraphs:
            text = "\n".join(line.strip() for line in p.get_text("\n").splitlines() if line.strip())
            if text:
                blocks.append(text)
        return blocks

    raw_text = "\n".join(line.strip() for line in body.get_text("\n").splitlines() if line.strip())
    return [raw_text] if raw_text else []


def _collect_block_entries(
    block: str, entries_by_code: dict[str, tuple[str, str, str]]
) -> None:
    """Split a text block containing one or more catalog course descriptions."""
    current_lines: list[str] = []
    current_meta: tuple[str, str, str] | None = None

    def _flush() -> None:
        if current_meta is None or not current_lines:
            return
        norm_code, display_code, title = current_meta
        full_text = "\n".join(current_lines).strip()
        if norm_code and full_text and norm_code not in entries_by_code:
            entries_by_code[norm_code] = (display_code, title, full_text)

    for line in block.splitlines():
        norm_code, display_code, title = _split_catalog_entry_title(line)
        if norm_code and ("(" in line or "ECTS" in line.upper() or len(title) >= 3):
            _flush()
            current_meta = (norm_code, display_code, title)
            current_lines = [line]
        elif current_meta is not None:
            current_lines.append(line)
    _flush()


def parse_catalog_descriptions(html: str) -> list[tuple[str, str, str, str]]:
    """Parse course description entries from a Boğaziçi department catalog page.

    Returns a list of (normalized_code, display_code, title, description_text).
    """
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    entries_by_code: dict[str, tuple[str, str, str]] = {}

    for acc in soup.find_all("div", class_="accordion"):
        header_text = _find_accordion_header_text(acc)
        if not any(kw in header_text for kw in _CATALOG_HEADER_KEYWORDS):
            continue
        blocks = _extract_accordion_blocks(acc)
        if blocks:
            _collect_block_entries("\n".join(blocks), entries_by_code)

    return [
        (norm_code, display_code, title, full_text)
        for norm_code, (display_code, title, full_text) in entries_by_code.items()
    ]
