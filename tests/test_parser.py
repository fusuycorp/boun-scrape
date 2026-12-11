"""Unit tests for HTML parsers (ViewState, Semesters, Departments, Schedules, Quota)."""

from pathlib import Path
import pytest

from boun_scrape.domain.models import Course, CourseSlot, Department, QuotaRecord, SessionType
from boun_scrape.scraper.parser import (
    extract_viewstate_and_semesters,
    normalize_course_code,
    parse_catalog_descriptions,
    parse_catalog_index,
    parse_course_description_page,
    parse_departments_from_html,
    parse_quota_from_html,
    parse_schedules_from_html,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def semester_html() -> str:
    with open(FIXTURES_DIR / "sample_semester.html", "r", encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def schedule_html() -> str:
    with open(FIXTURES_DIR / "sample_schedule.html", "r", encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def quota_html() -> str:
    with open(FIXTURES_DIR / "sample_quota.html", "r", encoding="utf-8") as f:
        return f.read()


class TestViewStateAndSemesters:
    """Tests for extracting ASP.NET form parameters and semester list."""

    def test_extract_from_sample_semester(self, semester_html: str) -> None:
        viewstate, semesters = extract_viewstate_and_semesters(semester_html)

        assert "__VIEWSTATE" in viewstate
        assert len(viewstate["__VIEWSTATE"]) > 50
        assert viewstate["__VIEWSTATEGENERATOR"] == "4BE93B14"
        assert "__EVENTVALIDATION" in viewstate
        assert len(viewstate["__EVENTVALIDATION"]) > 50

        assert len(semesters) > 0
        assert "2025/2026-3" in semesters
        assert "2024/2025-1" in semesters
        assert "1970/1971-1" in semesters

    def test_extract_empty_html(self) -> None:
        viewstate, semesters = extract_viewstate_and_semesters("")
        assert viewstate == {}
        assert semesters == []


class TestParseDepartments:
    """Tests for extracting department listings."""

    def test_parse_from_sample_semester(self, semester_html: str) -> None:
        departments = parse_departments_from_html(semester_html)

        assert len(departments) >= 2
        ec = next((d for d in departments if d.code == "EC"), None)
        assert ec is not None
        assert ec.name == "ECONOMICS"
        assert ec.bolum == "ECONOMICS"
        assert "donem=1970/1971-1" in (ec.url or "")

        ad = next((d for d in departments if d.code == "AD"), None)
        assert ad is not None
        assert ad.name == "MANAGEMENT"
        assert ad.bolum == "MANAGEMENT"

    def test_parse_departments_empty(self) -> None:
        assert parse_departments_from_html("") == []
        assert parse_departments_from_html("<html><body>No links here</body></html>") == []


class TestParseSchedules:
    """Tests for parsing course schedules and session continuation rows."""

    def test_parse_schedule_full(self, schedule_html: str) -> None:
        courses = parse_schedules_from_html(
            schedule_html, term="2024/2025-1", department_code="CMPE"
        )

        assert len(courses) == 4

        # 1. CMPE 150.01 with continuation Lab row
        cmpe150 = courses[0]
        assert cmpe150.term == "2024/2025-1"
        assert cmpe150.department == "CMPE"
        assert cmpe150.course_code == "CMPE 150"
        assert cmpe150.section == "01"
        assert cmpe150.course_name == "INTRODUCTION TO COMPUTING"
        assert cmpe150.credits == 3.0
        assert cmpe150.ects == 6.0
        assert cmpe150.instructor == "SUZAN USKUDARLI"
        assert cmpe150.delivery_method == "Face to Face"
        assert cmpe150.exam_location == "NH101"
        assert cmpe150.exam_date == "15.01.2025"
        assert cmpe150.required_for == "CMPE, EE"
        assert cmpe150.departments == "ALL"

        # Total 5 slots: 3 lecture slots + 2 lab slots from continuation row
        assert len(cmpe150.slots) == 5
        assert cmpe150.slots[0] == CourseSlot(
            day="M", hour="1", room="NH101", session_type=SessionType.CLASS, slot_order=0, slot_title="INTRODUCTION TO COMPUTING", instructor="SUZAN USKUDARLI"
        )
        assert cmpe150.slots[1] == CourseSlot(
            day="W", hour="2", room="NH102", session_type=SessionType.CLASS, slot_order=1, slot_title="INTRODUCTION TO COMPUTING", instructor="SUZAN USKUDARLI"
        )
        assert cmpe150.slots[2] == CourseSlot(
            day="F", hour="3", room="NH103", session_type=SessionType.CLASS, slot_order=2, slot_title="INTRODUCTION TO COMPUTING", instructor="SUZAN USKUDARLI"
        )
        assert cmpe150.slots[3] == CourseSlot(
            day="Th", hour="7", room="LAB1", session_type=SessionType.LAB, slot_order=3, slot_title="LAB", instructor="ASST. TA"
        )
        assert cmpe150.slots[4] == CourseSlot(
            day="Th", hour="8", room="LAB1", session_type=SessionType.LAB, slot_order=4, slot_title="LAB", instructor="ASST. TA"
        )

        # 2. MATH 101.01 with 2-digit hour partition and room replication
        math101 = courses[1]
        assert math101.course_code == "MATH 101"
        assert math101.section == "01"
        assert math101.credits == 4.0
        assert math101.ects == 7.5
        assert len(math101.slots) == 2
        assert math101.slots[0].hour == "10"
        assert math101.slots[0].room == "KB433"
        assert math101.slots[1].hour == "11"
        assert math101.slots[1].room == "KB433"

        # 3. MATH 492.01 with TBA
        math492 = courses[2]
        assert math492.course_code == "MATH 492"
        assert math492.credits == 0.0
        assert math492.ects == 4.0
        assert len(math492.slots) == 1
        assert math492.slots[0].day == "TBA"
        assert math492.slots[0].hour == "TBA"
        assert math492.slots[0].room == "TBA"

        # 4. HIST 105.01 with weekend days
        hist105 = courses[3]
        assert hist105.course_code == "HIST 105"
        assert len(hist105.slots) == 2
        assert hist105.slots[0].day == "St"
        assert hist105.slots[0].hour == "1"
        assert hist105.slots[0].room == "M2170"
        assert hist105.slots[1].day == "Su"
        assert hist105.slots[1].hour == "2"
        assert hist105.slots[1].room == "M2180"

    def test_parse_schedule_empty(self) -> None:
        assert parse_schedules_from_html("", "2024/2025-1", "CMPE") == []

    def test_parse_schedule_edge_cases(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>CMPE 150</td>
                <td>CMPE</td>
                <td>INTRO</td>
                <td>3,5</td>
                <td>N/A</td>
                <td>INSTRUCTOR</td>
                <td>MWF</td>
                <td>123</td>
                <td></td>
                <td></td>
                <td></td>
                <td></td>
                <td></td>
                <td></td>
                <td></td>
            </tr>
            <!-- Short row ignored -->
            <tr class="schtd">
                <td>SHORT ROW</td>
                <td>ONLY 2 CELLS</td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2024/2025-1", department_code="CMPE")
        assert len(courses) == 1
        assert courses[0].course_code == "CMPE 150"
        assert courses[0].section == ""
        assert courses[0].credits == 3.5
        assert courses[0].ects == 0.0

    def test_parse_schedules_merges_duplicate_course_sections(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>HIST 105.01</td>
                <td>HIST</td>
                <td>MODERN TURKEY</td>
                <td>3</td>
                <td>5</td>
                <td>PROF SMITH</td>
                <td>M M</td>
                <td>3 4</td>
                <td>In Class</td>
                <td></td>
                <td>NH 101</td>
                <td></td>
                <td></td>
                <td></td>
                <td></td>
            </tr>
            <!-- Duplicate course section row with different slot / instructor -->
            <tr class="schtd">
                <td>HIST 105.01</td>
                <td>HIST</td>
                <td>MODERN TURKEY</td>
                <td>3</td>
                <td>5</td>
                <td>DR DOE</td>
                <td>Th</td>
                <td>2</td>
                <td>In Class</td>
                <td></td>
                <td>NH 102</td>
                <td></td>
                <td></td>
                <td></td>
                <td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2024/2025-1", department_code="HIST")
        assert len(courses) == 1
        assert courses[0].course_code == "HIST 105"
        assert courses[0].section == "01"
        assert "PROF SMITH" in courses[0].instructor
        assert "DR DOE" in courses[0].instructor
        assert len(courses[0].slots) == 3

    def test_parse_schedules_deduplicates_identical_instructors_on_duplicate_rows(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>HIST 105.01</td><td>HIST</td><td>MODERN TURKEY</td><td>3</td><td>5</td>
                <td>DR. A, DR. B</td><td>M</td><td>1</td><td>In Class</td><td></td><td>NH 101</td>
                <td></td><td></td><td></td><td></td>
            </tr>
            <tr class="schtd">
                <td>HIST 105.01</td><td>HIST</td><td>MODERN TURKEY</td><td>3</td><td>5</td>
                <td>DR. A, DR. C</td><td>T</td><td>2</td><td>In Class</td><td></td><td>NH 102</td>
                <td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2024/2025-1", department_code="HIST")
        assert len(courses) == 1
        assert courses[0].instructor == "DR. A, DR. B, DR. C"
        assert courses[0].instructors == ["DR. A", "DR. B", "DR. C"]

    def test_multi_instructor_representation(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>MIS 131.01</td><td>MIS</td><td>INTRO TO MIS</td><td>3</td><td>5</td>
                <td>MEHMET EMİN ADANALI, JANE DOE</td><td>M</td><td>1</td><td>In Class</td><td></td><td>NH 101</td>
                <td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2024/2025-1", department_code="MIS")
        assert len(courses) == 1
        assert courses[0].instructor == "MEHMET EMİN ADANALI, JANE DOE"
        assert courses[0].instructors == ["MEHMET EMİN ADANALI", "JANE DOE"]

    def test_forward_fill_rooms_contiguous_hours(self) -> None:
        # Multi-hour lecture block with line break in rooms (İB 102<br>&nbsp;)
        html = """
        <table>
            <tr class="schtd">
                <td>MIS 131.01</td><td>MIS</td><td>INTRO TO MIS</td><td>3</td><td>5</td>
                <td>INSTRUCTOR</td><td>M M</td><td>4 5</td><td>In Class</td><td></td><td>İB 102<br>&nbsp;</td>
                <td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2024/2025-1", department_code="MIS")
        assert len(courses) == 1
        assert len(courses[0].slots) == 2
        assert courses[0].slots[0].hour == "4"
        assert courses[0].slots[0].room == "İB 102"
        assert courses[0].slots[1].hour == "5"
        assert courses[0].slots[1].room == "İB 102"

    def test_forward_fill_rooms_continuation_rows_and_session_boundaries(self) -> None:
        # Continuation row with contiguous hour forward fills, but distinct session type does not
        html = """
        <table>
            <tr class="schtd">
                <td>CMPE 150.01</td><td>CMPE</td><td>INTRO</td><td>3</td><td>5</td>
                <td>INSTRUCTOR</td><td>M</td><td>3</td><td>In Class</td><td></td><td>NH 101</td>
                <td></td><td></td><td></td><td></td>
            </tr>
            <!-- Continuation row: Lab at hour 4 with blank room should NOT take lecture room -->
            <tr class="schtd2">
                <td></td><td></td><td>LAB</td><td></td><td></td>
                <td>TA</td><td>M</td><td>4</td><td>In Class</td><td></td><td></td>
                <td></td><td></td><td></td><td></td>
            </tr>
            <!-- Continuation row: Lab at hour 7 with room LAB 1 -->
            <tr class="schtd2">
                <td></td><td></td><td>LAB</td><td></td><td></td>
                <td>TA</td><td>Th</td><td>7</td><td>In Class</td><td></td><td>LAB 1</td>
                <td></td><td></td><td></td><td></td>
            </tr>
            <!-- Continuation row: Lab at hour 8 with blank room immediately following hour 7 with LAB 1 -->
            <tr class="schtd2">
                <td></td><td></td><td>LAB</td><td></td><td></td>
                <td>TA</td><td>Th</td><td>8</td><td>In Class</td><td></td><td></td>
                <td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2024/2025-1", department_code="CMPE")
        assert len(courses) == 1
        slots = courses[0].slots
        assert len(slots) == 4
        # Slot 0: M 3 Lecture -> NH 101
        assert slots[0].day == "M" and slots[0].hour == "3" and slots[0].room == "NH 101"
        # Slot 1: M 4 LAB -> remains "" (did not cross session boundary from lecture)
        assert slots[1].day == "M" and slots[1].hour == "4" and slots[1].room == ""
        # Slot 2: Th 7 LAB -> LAB 1
        assert slots[2].day == "Th" and slots[2].hour == "7" and slots[2].room == "LAB 1"
        # Slot 3: Th 8 LAB -> forward-propagated LAB 1 from contiguous hour 7
        assert slots[3].day == "Th" and slots[3].hour == "8" and slots[3].room == "LAB 1"

    def test_forward_fill_rooms_non_contiguous_hours_breaks_propagation(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>CMPE 250.01</td><td>CMPE</td><td>DATA STRUCTURES</td><td>3</td><td>5</td>
                <td>INSTRUCTOR</td><td>M</td><td>1</td><td>In Class</td><td></td><td>BMB 1</td>
                <td></td><td></td><td></td><td></td>
            </tr>
            <tr class="schtd">
                <td>CMPE 250.01</td><td>CMPE</td><td>DATA STRUCTURES</td><td>3</td><td>5</td>
                <td>INSTRUCTOR</td><td>M</td><td>4</td><td>In Class</td><td></td><td></td>
                <td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2024/2025-1", department_code="CMPE")
        assert len(courses) == 1
        slots = courses[0].slots
        assert len(slots) == 2
        assert slots[0].hour == "1" and slots[0].room == "BMB 1"
        # Hour 4 does not immediately follow hour 1 -> blank room is NOT filled
        assert slots[1].hour == "4" and slots[1].room == ""

    def test_parse_schedules_with_extra_info_column_offset_shift(self) -> None:
        """Verify dynamic header parsing when an extra Info/Desc column is present (e.g. 2026/2027-1)."""
        html = """
        <table>
            <tr class="schtitle">
                <td>Code.Sec</td>
                <td>Abbr.</td>
                <td>Info</td>
                <td>Name</td>
                <td>Cr.</td>
                <td>Ects</td>
                <td>Instr.</td>
                <td>Days</td>
                <td>Hours</td>
                <td>Course Delivery Method</td>
                <td>Final Exam Location</td>
                <td>Rooms</td>
                <td>Exam Date</td>
                <td>Sl.</td>
                <td>Required for Dept.</td>
                <td>Departments</td>
            </tr>
            <tr class="schtd">
                <td>MATH 101.01</td>
                <td>MATH</td>
                <td><a href="#">Info</a></td>
                <td>CALCULUS I</td>
                <td>4.0</td>
                <td>7.5</td>
                <td>FATİH F. YILMAZ</td>
                <td>MWF</td>
                <td>345</td>
                <td>Face to Face</td>
                <td>M 1171</td>
                <td>M 1171 | M 1171 | M 1171</td>
                <td>15.01.2027</td>
                <td>1</td>
                <td>ALL</td>
                <td>ALL</td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2026/2027-1", department_code="MATH")
        assert len(courses) == 1
        c = courses[0]
        assert c.course_code == "MATH 101"
        assert c.section == "01"
        assert c.course_name == "CALCULUS I"
        assert c.credits == 4.0
        assert c.ects == 7.5
        assert c.instructor == "FATİH F. YILMAZ"
        assert c.delivery_method == "Face to Face"
        assert c.exam_location == "M 1171"
        assert c.exam_date == "15.01.2027"
        assert len(c.slots) == 3
        assert [s.day for s in c.slots] == ["M", "W", "F"]
        assert [s.hour for s in c.slots] == ["3", "4", "5"]
        assert [s.room for s in c.slots] == ["M 1171", "M 1171", "M 1171"]


class TestParseQuota:
    """Tests for parsing course quota tables and statuses."""

    def test_parse_quota_records(self, quota_html: str) -> None:
        records = parse_quota_from_html(quota_html)

        assert len(records) == 5

        # 1. Standard open quota
        cmpe = records[0]
        assert cmpe.department == "CMPE"
        assert cmpe.status == "Open"
        assert cmpe.quota == "45"
        assert cmpe.current == "30"
        assert cmpe.quota_numeric == 45
        assert cmpe.current_numeric == 30
        assert cmpe.is_consent is False
        assert cmpe.is_unlimited is False
        assert cmpe.available == 15

        # 2. Closed quota
        ee = records[1]
        assert ee.department == "EE"
        assert ee.status == "Closed"
        assert ee.quota_numeric == 10
        assert ee.current_numeric == 10
        assert ee.available == 0

        # 3. Consent quota
        ie = records[2]
        assert ie.department == "IE"
        assert ie.status == "Consent"
        assert ie.is_consent is True
        assert ie.quota_numeric is None
        assert ie.current_numeric == 5
        assert ie.available is None

        # 4. Unlimited quota
        all_dept = records[3]
        assert all_dept.department == "ALL"
        assert all_dept.is_unlimited is True
        assert all_dept.quota_numeric is None
        assert all_dept.current_numeric == 12
        assert all_dept.available is None

        # 5. Zero quota
        math = records[4]
        assert math.department == "MATH"
        assert math.quota_numeric == 0
        assert math.current_numeric == 0
        assert math.available == 0

    def test_parse_quota_empty(self) -> None:
        assert parse_quota_from_html("") == []
        assert parse_quota_from_html("<html><body>No tables</body></html>") == []

    def test_parse_quota_case_insensitive_and_short_rows(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>PHYS</td>
                <td>CONSENT REQUIRED</td>
                <td>consent</td>
                <td>3</td>
            </tr>
            <tr class="schtd">
                <td>TOO SHORT</td>
                <td>CELL</td>
            </tr>
        </table>
        """
        records = parse_quota_from_html(html)
        assert len(records) == 1
        assert records[0].department == "PHYS"
        assert records[0].is_consent is True
        assert records[0].current_numeric == 3


class TestDescAndCatalogParsers:
    """Tests for Desc. popup URLs, intermediate description pages, and university catalog HTML."""

    def test_parse_schedule_extracts_desc_window_open_url(self) -> None:
        html = """
        <table>
            <tr class="schtitle">
                <td>Code.Sec</td><td>Desc.</td><td>Name</td><td>Cr.</td><td>Ects</td>
                <td>Info</td><td>Instr.</td><td>Days</td><td>Hours</td><td>Delivery</td>
                <td>Exam Loc.</td><td>Rooms</td><td>Exam Date</td><td>S.L.</td><td>Req.</td><td>Dept.</td>
            </tr>
            <tr class="schtd2">
                <td><font style="font-size:12px">CHEM100.01</font>&nbsp;</td>
                <td><a href="#" onclick="javascript:window.open(&quot;/scripts/schedule/coursedescription.asp?course=CHEM100&amp;section=01&amp;term=2026/2027-1&quot;,&quot;schwin&quot;,&quot;width=820&quot;)">Desc.</a></td>
                <td>ORIENTATION TO CHEMISTRY&nbsp;</td>
                <td>1&nbsp;</td><td>2&nbsp;</td>
                <td><a href="#" onclick="javascript:showQuota('CHEM','100','01','2026/2027-1');">Info</a>&nbsp;</td>
                <td>AYŞE NEREN ÖKTE&nbsp;</td>
                <td>M&nbsp;</td><td>8&nbsp;</td><td> &nbsp;</td><td> &nbsp;</td>
                <td><span>NH 102</span>&nbsp;</td>
                <td>&nbsp;</td><td>&nbsp;</td><td>&nbsp;</td><td>&nbsp;</td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2026/2027-1", department_code="CHEM")
        assert len(courses) == 1
        c = courses[0]
        assert c.course_code == "CHEM100"
        assert c.section == "01"
        assert c.desc_url == "/scripts/schedule/coursedescription.asp?course=CHEM100&section=01&term=2026/2027-1"
        assert c.instructor == "AYŞE NEREN ÖKTE"
        assert len(c.slots) == 1
        assert c.slots[0].room == "NH 102"

    def test_parse_course_description_page_with_and_without_syllabus(self) -> None:
        html_with_syl = """
        <table>
          <tr><td><a href="http://www.bogazici.edu.tr/tr-TR/Content/Akademik/Lisans_Katalogu" target="_blank">Course Description</a></td></tr>
          <tr><td><a href="/scripts/instructor/coursedescriptions/2026-2027-1/CHEM10101.PDF" target="_new">Download Syllabus of This Course</a></td></tr>
        </table>
        """
        desc_link, syl_link = parse_course_description_page(html_with_syl)
        assert desc_link == "http://www.bogazici.edu.tr/tr-TR/Content/Akademik/Lisans_Katalogu"
        assert syl_link == "/scripts/instructor/coursedescriptions/2026-2027-1/CHEM10101.PDF"

        html_no_syl = """
        <table>
          <tr><td><a href="http://www.bogazici.edu.tr/tr-TR/Content/Akademik/Lisans_Katalogu">Course Description</a></td></tr>
        </table>
        """
        desc_link2, syl_link2 = parse_course_description_page(html_no_syl)
        assert desc_link2 == "http://www.bogazici.edu.tr/tr-TR/Content/Akademik/Lisans_Katalogu"
        assert syl_link2 == ""

    def test_parse_catalog_index_and_descriptions(self) -> None:
        index_html = """
        <ul class="site-map-list-content2">
            <li><a href="/tr/pages/lisans-programlari/44">Kimya Bölümü</a></li>
            <li><a href="https://bogazici.edu.tr/tr/pages/lisans-programlari/44">Dup</a></li>
            <li><a href="/tr/pages/lisansustu-programlari/374">Bilişsel Bilim</a></li>
        </ul>
        """
        links = parse_catalog_index(index_html)
        assert links == [
            ("Kimya Bölümü", "https://bogazici.edu.tr/tr/pages/lisans-programlari/44"),
            ("Bilişsel Bilim", "https://bogazici.edu.tr/tr/pages/lisansustu-programlari/374"),
        ]

        dept_html = """
        <div class="accordion"><a>UNDERGRADUATE PROGRAM</a><div class="accordion-text"><p>Curriculum table</p></div></div>
        <div class="accordion"><a>COURSE DESCRIPTION</a>
            <div class="accordion-text flex-col">
                <p><strong>CHEM 100 Orientation to Chemistry (1+0+0) 1 ECTS 2<br/>
                (Kimyaya Yönlendirme)</strong><br/>
                A general overview of Chemistry and lab safety.</p>
                <p><!--<p><strong>CHEM 999 Old Commented Course (3+0+0) 3 ECTS 5</strong><br/>Ignored.</p>--></p>
                <p><strong>COGS 500 Introduction to Cognitive Science (3+0+0) 3 ECTS 6</strong><br/>
                Interdisciplinary study of mind.</p>
            </div>
        </div>
        """
        entries = parse_catalog_descriptions(dept_html)
        assert len(entries) == 2
        assert entries[0][0] == "CHEM100"
        assert entries[0][1] == "CHEM 100"
        assert entries[0][2] == "Orientation to Chemistry"
        assert "A general overview of Chemistry" in entries[0][3]
        assert entries[1][0] == "COGS500"
        assert normalize_course_code(" chem 101 ") == "CHEM101"

    def test_parse_turkish_uppercase_catalog_headers_and_h4(self) -> None:
        html = """
        <div class="accordion">
            <div class="icon">+</div>
            <h4>DERS TANIMLARI VE İÇERİKLERİ</h4>
            <div class="accordion-text">
                <p><strong>PHYS 101 Physics I (3+0+2) 4 ECTS 6</strong><br/>
                Mekanik ve termodinamik temel kavramları.</p>
            </div>
        </div>
        <div class="accordion">
            <a>ÖĞRETİM PLANI</a>
            <div class="accordion-text">
                <p><strong>PHYS 999 Curriculum Row</strong></p>
            </div>
        </div>
        """
        entries = parse_catalog_descriptions(html)
        assert len(entries) == 1
        assert entries[0][0] == "PHYS101"
        assert "Mekanik ve termodinamik" in entries[0][3]

    def test_parse_course_description_page_turkish_uppercase_labels(self) -> None:
        html = """
        <table>
          <tr><td><a href="https://bogazici.edu.tr/tr/ders-tanimi">DERS TANIMI</a></td></tr>
          <tr><td><a href="/scripts/instructor/FIZ101.PDF">DERS İZLENCESİ İNDİR</a></td></tr>
        </table>
        """
        desc_link, syl_link = parse_course_description_page(html)
        assert desc_link == "https://bogazici.edu.tr/tr/ders-tanimi"
        assert syl_link == "/scripts/instructor/FIZ101.PDF"


class TestMis251AndSessionTypeRegressions:
    """End-to-end parser regressions for MIS 251 multi-room cells and PS/Lab/Class isolation."""

    @pytest.mark.parametrize(
        "rooms_cell",
        [
            "<span>NH 103</span>|<span>HD 301</span>|<span>HD 301</span>",
            "NH 103<br>\r\nHD 301<br>\r\nHD 301",
            "<span>NH 103</span><br>\r\n<span>HD 301</span><br>\r\n<span>HD 301</span>",
            "<span>NH 103</span>|<br><span>HD 301</span>|<br><span>HD 301</span>",
        ],
    )
    def test_mis251_preserves_exact_rooms_and_ps_session_type(self, rooms_cell: str) -> None:
        html = f"""
        <table>
            <tr class="schtd">
                <td>MIS 251.01</td><td></td><td>INFORMATION TECHNOLOGY INFRASTRUCTURES</td><td>3</td><td>6</td>
                <td>BİLGİN METİN</td><td>TThTh</td><td>878</td><td>In Class</td><td></td>
                <td>{rooms_cell}</td><td></td><td></td><td></td><td></td>
            </tr>
            <tr class="schtd2">
                <td></td><td></td><td>P.S.</td><td></td><td></td>
                <td>TA STAFF</td><td>T</td><td>7</td><td>In Class</td><td></td>
                <td>BM B4</td><td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2026/2027-1", department_code="MIS")
        assert len(courses) == 1
        slots = courses[0].slots
        assert [(s.day, s.hour, s.room, s.session_type, s.slot_order) for s in slots] == [
            ("T", "8", "NH 103", SessionType.CLASS, 0),
            ("Th", "7", "HD 301", SessionType.CLASS, 1),
            ("Th", "8", "HD 301", SessionType.CLASS, 2),
            ("T", "7", "BM B4", SessionType.PS, 3),
        ]

    def test_same_day_br_crlf_never_overwrites_hd301_with_nh103_x3(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>MIS 251.01</td><td></td><td>SYSTEMS ANALYSIS</td><td>3</td><td>6</td>
                <td>PROF</td><td>MMM</td><td>345</td><td>In Class</td><td></td>
                <td>NH 103<br>\r\nHD 301<br>\r\nHD 301</td><td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2026/2027-1", department_code="MIS")
        assert [s.room for s in courses[0].slots] == ["NH 103", "HD 301", "HD 301"]

    def test_leading_nbsp_br_preserves_empty_slot_zero_and_lone_nbsp_stays_empty(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>MIS 251.01</td><td></td><td>INFORMATION TECHNOLOGY INFRASTRUCTURES</td><td>3</td><td>6</td>
                <td>BİLGİN METİN</td><td>TThTh</td><td>878</td><td>In Class</td><td></td>
                <td>&nbsp;<br>\r\nHD 301<br>\r\nHD 301</td><td></td><td></td><td></td><td></td>
            </tr>
            <tr class="schtd2">
                <td></td><td></td><td>P.S.</td><td></td><td></td>
                <td>TA STAFF</td><td>T</td><td>7</td><td>In Class</td><td></td>
                <td>BM B4</td><td></td><td></td><td></td><td></td>
            </tr>
            <tr class="schtd">
                <td>MIS 252.01</td><td></td><td>UNASSIGNED ROOMS</td><td>3</td><td>6</td>
                <td>PROF</td><td>MWF</td><td>123</td><td>In Class</td><td></td>
                <td>&nbsp;</td><td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2026/2027-1", department_code="MIS")
        assert [(s.day, s.hour, s.room, s.session_type, s.slot_order) for s in courses[0].slots] == [
            ("T", "8", "", SessionType.CLASS, 0),
            ("Th", "7", "HD 301", SessionType.CLASS, 1),
            ("Th", "8", "HD 301", SessionType.CLASS, 2),
            ("T", "7", "BM B4", SessionType.PS, 3),
        ]
        assert [s.room for s in courses[1].slots] == ["", "", ""]

    def test_forward_fill_never_bleeds_across_ps_and_class_even_with_blank_title(self) -> None:
        # Contiguous T 7 (P.S.) in BM B4 immediately before T 8 (Class) with blank room
        html = """
        <table>
            <tr class="schtd">
                <td>MIS 251.01</td><td></td><td></td><td>3</td><td>6</td>
                <td>PROF</td><td>T</td><td>8</td><td>In Class</td><td></td>
                <td></td><td></td><td></td><td></td><td></td>
            </tr>
            <tr class="schtd2">
                <td></td><td></td><td>P.S.</td><td></td><td></td>
                <td>TA</td><td>T</td><td>7</td><td>In Class</td><td></td>
                <td>BM B4</td><td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2026/2027-1", department_code="MIS")
        class_slot = next(s for s in courses[0].slots if s.session_type == SessionType.CLASS)
        ps_slot = next(s for s in courses[0].slots if s.session_type == SessionType.PS)
        assert ps_slot.room == "BM B4"
        assert class_slot.room == ""

    def test_primary_course_titles_with_ps_or_lab_substrings_remain_class(self) -> None:
        html = """
        <table>
            <tr class="schtd">
                <td>PSY 101.01</td><td></td><td>PSYCHOLOGY</td><td>3</td><td>5</td>
                <td>DR. A</td><td>M</td><td>1</td><td>In Class</td><td></td><td>NH 101</td>
                <td></td><td></td><td></td><td></td>
            </tr>
            <tr class="schtd">
                <td>CHEM 105.01</td><td></td><td>GENERAL CHEMISTRY LABORATORY</td><td>2</td><td>4</td>
                <td>DR. B</td><td>W</td><td>3</td><td>In Class</td><td></td><td>KB 201</td>
                <td></td><td></td><td></td><td></td>
            </tr>
            <tr class="schtd2">
                <td></td><td></td><td>LAB</td><td></td><td></td>
                <td>TA C</td><td>W</td><td>4</td><td>In Class</td><td></td><td>KB 202</td>
                <td></td><td></td><td></td><td></td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, term="2026/2027-1", department_code="MIX")
        assert courses[0].slots[0].session_type == SessionType.CLASS
        assert courses[1].slots[0].session_type == SessionType.CLASS
        assert courses[1].slots[1].session_type == SessionType.LAB

    def test_parse_catalog_descriptions_special_topics_two_digit_codes(self) -> None:
        html = """
        <div class="accordion"><a>COURSE DESCRIPTION</a>
            <div class="accordion-text flex-col">
                <p><strong>CMPE 150 Introduction to Computing (3+0+2) 3 ECTS 5</strong><br/>
                Introductory computing concepts.</p>
                <p><strong>CMPE 48A Special Topics in Computer Engineering (3+0+0) 3 ECTS 6</strong><br/>
                Advanced seminar on distributed protocols.</p>
                <p><strong>HIST 49S Special Studies in History (3+0+0) 3 ECTS 5</strong><br/>
                Archival methodology seminar.</p>
            </div>
        </div>
        """
        entries = parse_catalog_descriptions(html)
        by_code = {code: (disp, title, text) for code, disp, title, text in entries}
        assert set(by_code.keys()) == {"CMPE150", "CMPE48A", "HIST49S"}
        assert "distributed protocols" not in by_code["CMPE150"][2]
        assert by_code["CMPE48A"][0] == "CMPE 48A"
        assert by_code["CMPE48A"][1] == "Special Topics in Computer Engineering"
        assert "distributed protocols" in by_code["CMPE48A"][2]
        assert by_code["HIST49S"][0] == "HIST 49S"
        assert "Archival methodology" in by_code["HIST49S"][2]

    def test_desc_url_bare_section_entity_never_corrupts_to_section_sign(self) -> None:
        html = """
        <table>
            <tr class="schtitle">
                <td>Code.Sec</td><td>Desc.</td><td>Name</td><td>Cr.</td><td>Ects</td>
                <td>Info</td><td>Instr.</td><td>Days</td><td>Hours</td><td>Rooms</td>
            </tr>
            <tr class="schtd">
                <td>CMPE150.01</td>
                <td><a href="#" onclick='javascript:window.open("/scripts/schedule/coursedescription.asp?course=CMPE150&section=01&term=2026/2027-1","schwin","width=820")'>Desc.</a></td>
                <td>INTRO TO COMPUTING</td><td>3</td><td>5</td>
                <td>Info</td><td>PROF A</td><td>M</td><td>5</td><td>NH 401</td>
            </tr>
            <tr class="schtd2">
                <td>CMPE150.02</td>
                <td><a href="#" onclick='javascript:window.open("/scripts/schedule/coursedescription.asp?course=CMPE150\u00a7ion=02&term=2026/2027-1","schwin","width=820")'>Desc.</a></td>
                <td>INTRO TO COMPUTING</td><td>3</td><td>5</td>
                <td>Info</td><td>PROF B</td><td>T</td><td>6</td><td>NH 402</td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, "2026/2027-1", "CMPE")
        assert len(courses) == 2
        assert courses[0].desc_url == "/scripts/schedule/coursedescription.asp?course=CMPE150&section=01&term=2026/2027-1"
        assert courses[1].desc_url == "/scripts/schedule/coursedescription.asp?course=CMPE150&section=02&term=2026/2027-1"
        assert "§" not in courses[0].desc_url and "§" not in courses[1].desc_url

    def test_parse_schedules_phys585_leading_pipe_and_ger202_monotonic_hours(self) -> None:
        html = """
        <table>
            <tr class="schtitle">
                <td>Code.Sec</td><td>Desc.</td><td>Name</td><td>Cr.</td><td>Ects</td>
                <td>Info</td><td>Instr.</td><td>Days</td><td>Hours</td><td>Rooms</td>
            </tr>
            <tr class="schtd">
                <td>PHYS585.01</td><td></td><td>QFT I</td><td>4</td><td>10</td>
                <td>Info</td><td>CAN KOZÇAZ</td><td>MMTT</td><td>10111011</td>
                <td> <span style="color:red">|</span> <span>N/A</span> <span style="color:red">|</span> <span>KB SHANNON-232</span> <span style="color:red">|</span> <span>KB SHANNON-232</span>&nbsp;</td>
            </tr>
            <tr class="schtd2">
                <td>GER 202.01</td><td></td><td>GERMAN II</td><td>4</td><td>6</td>
                <td>Info</td><td>PROF G</td><td>MMMTTT</td><td>1211134</td>
                <td>TB 101 | TB 101 | TB 102 | TB 103 | TB 103 | TB 103</td>
            </tr>
        </table>
        """
        courses = parse_schedules_from_html(html, "2026/2027-1", "PHYS")
        phys = courses[0]
        assert [(s.day, s.hour, s.room) for s in phys.slots] == [
            ("M", "10", ""),
            ("M", "11", "N/A"),
            ("T", "10", "KB SHANNON-232"),
            ("T", "11", "KB SHANNON-232"),
        ]
        ger = courses[1]
        assert [(s.day, s.hour) for s in ger.slots] == [
            ("M", "1"),
            ("M", "2"),
            ("M", "11"),
            ("T", "1"),
            ("T", "3"),
            ("T", "4"),
        ]
