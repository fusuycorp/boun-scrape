"""Unit tests for schedule slot tokenization."""

import pytest
from bs4 import BeautifulSoup
from boun_scrape.domain.models import CourseSlot, SessionType
from boun_scrape.scraper.slot_tokenizer import (
    bind_rooms,
    build_slots,
    classify_session_type,
    extract_room_tokens,
    parse_days,
    parse_hours,
    parse_rooms,
)


class TestParseDays:
    """Tests for 2-character lookahead day tokenization."""

    def test_single_letter_days(self) -> None:
        assert parse_days("M") == ["M"]
        assert parse_days("T") == ["T"]
        assert parse_days("W") == ["W"]
        assert parse_days("F") == ["F"]
        assert parse_days("MWF") == ["M", "W", "F"]

    def test_two_letter_lookahead_days(self) -> None:
        assert parse_days("Th") == ["Th"]
        assert parse_days("St") == ["St"]
        assert parse_days("Su") == ["Su"]
        assert parse_days("MTh") == ["M", "Th"]
        assert parse_days("TTh") == ["T", "Th"]
        assert parse_days("MWThF") == ["M", "W", "Th", "F"]
        assert parse_days("StSu") == ["St", "Su"]
        assert parse_days("ThFSt") == ["Th", "F", "St"]

    def test_tba_and_whitespace(self) -> None:
        assert parse_days("TBA") == ["TBA"]
        assert parse_days("  TBA  ") == ["TBA"]
        assert parse_days(" M W F ") == ["M", "W", "F"]
        assert parse_days(" T Th ") == ["T", "Th"]

    def test_empty_and_none(self) -> None:
        assert parse_days("") == []
        assert parse_days("   ") == []
        assert parse_days(None) == []

    def test_case_insensitive_and_rejects_garbage(self) -> None:
        assert parse_days("TH") == ["Th"]
        assert parse_days("tba") == ["TBA"]
        assert parse_days("STSU") == ["St", "Su"]
        assert parse_days("M, W") == ["M", "W"]
        assert parse_days("N/A") == []
        assert parse_days("-") == []


class TestParseHours:
    """Tests for algebraic hour partition."""

    def test_single_digit_hours(self) -> None:
        assert parse_hours("123", 3) == ["1", "2", "3"]
        assert parse_hours("12", 2) == ["1", "2"]
        assert parse_hours("5", 1) == ["5"]

    def test_two_digit_algebraic_partition(self) -> None:
        # 1 two-digit hour (10) and 2 single-digit hours (8, 9)
        assert parse_hours("8910", 3) == ["8", "9", "10"]
        # 2 two-digit hours (10, 11)
        assert parse_hours("1011", 2) == ["10", "11"]
        # 3 two-digit hours (10, 11, 12)
        assert parse_hours("101112", 3) == ["10", "11", "12"]
        # 2 single-digit (3, 4) and 2 two-digit (11, 12)
        assert parse_hours("341112", 4) == ["3", "4", "11", "12"]
        # 4 two-digit hours (11, 12, 13, 14)
        assert parse_hours("11121314", 4) == ["11", "12", "13", "14"]

    def test_single_digit_period_one_before_two_digit_period(self) -> None:
        # Period 1 immediately followed by period 10 — a naive left-to-right
        # greedy scan misreads "11" as a two-digit token, yielding ["11", "0"].
        assert parse_hours("110", 2) == ["1", "10"]
        assert parse_hours("1213", 3) == ["1", "2", "13"]

    def test_day_aware_monotonic_partition_ger_202(self) -> None:
        # 2026/2027-1 GER 202.01: MMMTTT + 1211134 -> M1, M2, M11, T1, T3, T4 (not M1, M2, M1, T1, T13, T4)
        days = parse_days("MMMTTT")
        assert parse_hours("1211134", len(days), days=days) == ["1", "2", "11", "1", "3", "4"]
        # Multi-day non-monotonic across different days still works cleanly
        assert parse_hours("1078", 3, days=["M", "T", "T"]) == ["10", "7", "8"]
        assert parse_hours("1112", 3, days=["M", "M", "T"]) == ["1", "11", "2"]
        assert parse_hours("10111011", 4, days=["M", "M", "T", "T"]) == ["10", "11", "10", "11"]

    def test_space_separated_tokens(self) -> None:
        assert parse_hours("1 2 3", 3) == ["1", "2", "3"]
        assert parse_hours("10 11", 2) == ["10", "11"]

    def test_tba_and_empty(self) -> None:
        assert parse_hours("TBA", 3) == ["TBA", "TBA", "TBA"]
        assert parse_hours("  TBA  ", 2) == ["TBA", "TBA"]
        assert parse_hours("", 2) == ["", ""]
        assert parse_hours(None, 2) == ["", ""]

    def test_edge_cases(self) -> None:
        assert parse_hours("123", 0) == []
        assert parse_hours("123", -1) == []
        # Shorter hour string padded with empty string
        assert parse_hours("1", 2) == ["1", ""]


class TestParseRooms:
    """Tests for room replication, delimiter splitting, and padding."""

    def test_single_room_replication(self) -> None:
        assert parse_rooms("NH101", 3) == ["NH101", "NH101", "NH101"]
        assert parse_rooms("KB433", 1) == ["KB433"]

    def test_delimited_rooms(self) -> None:
        assert parse_rooms("NH101 | NH102 | NH103", 3) == ["NH101", "NH102", "NH103"]
        assert parse_rooms("KB433|KB434", 2) == ["KB433", "KB434"]
        assert parse_rooms("M2170\nM2180", 2) == ["M2170", "M2180"]

    def test_padding_and_slicing(self) -> None:
        # Fewer rooms than slots -> preserve blank placeholders (contiguous same-day fill happens in forward_fill_course_slots)
        assert parse_rooms("NH101 | NH102", 3) == ["NH101", "NH102", ""]
        # More rooms than slots -> slice to num_slots
        assert parse_rooms("A | B | C | D", 2) == ["A", "B"]

    def test_forward_fill_multi_hour_blocks(self) -> None:
        # parse_rooms preserves positional blanks so cross-day slots never bleed; contiguous same-day fill runs in forward_fill_course_slots.
        assert parse_rooms("İB 102 | ", 2) == ["İB 102", ""]
        assert parse_rooms("HH 108 LAB | ", 2) == ["HH 108 LAB", ""]
        assert parse_rooms("NH101 | | ", 3) == ["NH101", "", ""]

    def test_entities_and_empty(self) -> None:
        assert parse_rooms("&nbsp;", 2) == ["", ""]
        assert parse_rooms("  &nbsp;  ", 3) == ["", "", ""]
        assert parse_rooms("", 2) == ["", ""]
        assert parse_rooms(None, 2) == ["", ""]
        assert parse_rooms("TBA", 2) == ["TBA", "TBA"]

    def test_zero_or_negative_slots(self) -> None:
        assert parse_rooms("NH101", 0) == []
        assert parse_rooms("NH101", -2) == []

    def test_crlf_and_combined_separators(self) -> None:
        assert parse_rooms("NH 103\r\nHD 301\r\nHD 301", 3) == ["NH 103", "HD 301", "HD 301"]
        assert parse_rooms("NH 103 |\nHD 301 |\nHD 301", 3) == ["NH 103", "HD 301", "HD 301"]
        assert parse_rooms("NH 103 | | HD 301", 3) == ["NH 103", "", "HD 301"]


class TestExtractRoomTokensDOM:
    """Tests for DOM-first room extraction across BOUN HTML variations."""

    @pytest.mark.parametrize(
        ("td_html", "expected"),
        [
            ("<td><span>NH 103</span>|<span>HD 301</span>|<span>HD 301</span></td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td>NH 103<br>\r\nHD 301<br>\r\nHD 301</td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td><span>NH 103</span><br>\n<span>HD 301</span><br>\n<span>HD 301</span></td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td><span>NH 103</span>|<br><span>HD 301</span>|<br><span>HD 301</span></td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td>NH 103<br>|HD 301<br>|HD 301</td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td><br>NH 103<br>HD 301<br>HD 301<br></td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td><div>NH 103</div><div>HD 301</div><div>HD 301</div></td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td><p>NH 103</p><p>HD 301</p><p>HD 301</p></td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td><span>NH 103</span><span>HD 301</span><span>HD 301</span></td>", ["NH 103", "HD 301", "HD 301"]),
            ("<td>NH 103<br>&nbsp;<br>HD 301</td>", ["NH 103", "", "HD 301"]),
            ("<td>&nbsp;<br>\r\nHD 301<br>\r\nHD 301</td>", ["", "HD 301", "HD 301"]),
        ],
    )
    def test_dom_multi_room_variants(self, td_html: str, expected: list[str]) -> None:
        cell = BeautifulSoup(td_html, "html.parser").td
        tokens, was_delimited = extract_room_tokens(cell, 3)
        assert bind_rooms(tokens, 3, was_delimited=was_delimited) == expected

    def test_dom_lone_nbsp_remains_empty(self) -> None:
        cell = BeautifulSoup("<td>&nbsp;</td>", "html.parser").td
        tokens, was_delimited = extract_room_tokens(cell, 3)
        assert tokens == []
        assert was_delimited is False
        assert bind_rooms(tokens, 3, was_delimited=was_delimited) == ["", "", ""]

    def test_dom_single_room_in_div_or_span_replicates(self) -> None:
        for td_html in ("<td><div>NH 103</div></td>", "<td><span>NH 103</span>&nbsp;</td>"):
            cell = BeautifulSoup(td_html, "html.parser").td
            tokens, was_delimited = extract_room_tokens(cell, 2)
            assert was_delimited is False
            assert bind_rooms(tokens, 2, was_delimited=was_delimited) == ["NH 103", "NH 103"]

    def test_leading_space_before_pipe_preserves_blank_slot_zero_phys585(self) -> None:
        # 2026/2027-1 PHYS585.01: leading ASCII space before red '|' must emit slot 0 blank placeholder
        td_html = (
            '<td> <span style="color:red">|</span> '
            '<span>N/A</span> <span style="color:red">|</span> '
            '<span>KB SHANNON-232</span> <span style="color:red">|</span> '
            "<span>KB SHANNON-232</span>&nbsp;</td>"
        )
        cell = BeautifulSoup(td_html, "html.parser").td
        tokens, was_delimited = extract_room_tokens(cell, 4)
        assert was_delimited is True
        assert bind_rooms(tokens, 4, was_delimited=was_delimited) == [
            "",
            "N/A",
            "KB SHANNON-232",
            "KB SHANNON-232",
        ]
        assert parse_rooms(" | N/A | KB SHANNON-232 | KB SHANNON-232", 4) == [
            "",
            "N/A",
            "KB SHANNON-232",
            "KB SHANNON-232",
        ]


class TestClassifySessionType:
    """Tests for parse-boundary session type classification."""

    @pytest.mark.parametrize(
        ("title", "is_cont", "expected"),
        [
            ("P.S.", True, SessionType.PS),
            ("P.S.", False, SessionType.PS),
            ("PS", True, SessionType.PS),
            ("P.S. 1", True, SessionType.PS),
            ("Problem Session", True, SessionType.PS),
            ("Uygulama", True, SessionType.PS),
            ("UYGULAMA 2", True, SessionType.PS),
            ("LAB", True, SessionType.LAB),
            ("LAB2", True, SessionType.LAB),
            ("Laboratory", True, SessionType.LAB),
            ("Laboratuvar", True, SessionType.LAB),
            ("PSYCHOLOGY", False, SessionType.CLASS),
            ("GENERAL CHEMISTRY LABORATORY", False, SessionType.CLASS),
            ("WORKSHOPS IN DESIGN", False, SessionType.CLASS),
            ("COLLABORATION SYSTEMS", False, SessionType.CLASS),
            ("INFORMATION TECHNOLOGY INFRASTRUCTURES", False, SessionType.CLASS),
            ("", False, SessionType.CLASS),
            (None, True, SessionType.CLASS),
        ],
    )
    def test_classify_session_type_cases(
        self, title: str | None, is_cont: bool, expected: SessionType
    ) -> None:
        assert classify_session_type(title, is_continuation=is_cont) == expected


class TestBuildSlots:
    """Tests for composite CourseSlot construction."""

    def test_standard_3_slot_course(self) -> None:
        slots = build_slots(
            day_str="MWF",
            hour_str="123",
            room_raw="NH101",
            slot_title="CMPE 150.01",
            instructor="SUZAN USKUDARLI",
        )
        assert len(slots) == 3
        assert slots[0] == CourseSlot(
            day="M", hour="1", room="NH101", session_type=SessionType.CLASS, slot_order=0, slot_title="CMPE 150.01", instructor="SUZAN USKUDARLI"
        )
        assert slots[1] == CourseSlot(
            day="W", hour="2", room="NH101", session_type=SessionType.CLASS, slot_order=1, slot_title="CMPE 150.01", instructor="SUZAN USKUDARLI"
        )
        assert slots[2] == CourseSlot(
            day="F", hour="3", room="NH101", session_type=SessionType.CLASS, slot_order=2, slot_title="CMPE 150.01", instructor="SUZAN USKUDARLI"
        )

    def test_two_digit_hours_with_multiple_rooms(self) -> None:
        slots = build_slots(
            day_str="TTh",
            hour_str="1011",
            room_raw="KB433 | KB434",
            slot_title="MATH 101.01",
            instructor="ALP BADER",
        )
        assert len(slots) == 2
        assert slots[0] == CourseSlot(
            day="T", hour="10", room="KB433", session_type=SessionType.CLASS, slot_order=0, slot_title="MATH 101.01", instructor="ALP BADER"
        )
        assert slots[1] == CourseSlot(
            day="Th", hour="11", room="KB434", session_type=SessionType.CLASS, slot_order=1, slot_title="MATH 101.01", instructor="ALP BADER"
        )

    def test_tba_course(self) -> None:
        slots = build_slots(
            day_str="TBA",
            hour_str="TBA",
            room_raw="TBA",
            slot_title="PROJECT",
            instructor="STAFF",
        )
        assert len(slots) == 1
        assert slots[0] == CourseSlot(
            day="TBA", hour="TBA", room="TBA", session_type=SessionType.CLASS, slot_order=0, slot_title="PROJECT", instructor="STAFF"
        )

    def test_empty_day_returns_empty(self) -> None:
        assert build_slots(day_str="", hour_str="", room_raw="") == []
        assert build_slots(day_str=None, hour_str=None, room_raw=None) == []
