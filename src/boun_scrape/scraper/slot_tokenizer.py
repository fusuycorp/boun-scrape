"""Slot tokenizer: day lookahead, hour algebraic partition, DOM room binding, and session typing."""

import re
from bs4 import Comment, NavigableString, Tag

from boun_scrape.domain.models import CourseSlot, SessionType

_TR_FOLD_TABLE = str.maketrans(
    {
        "İ": "i",
        "I": "i",
        "ı": "i",
        "Ş": "s",
        "ş": "s",
        "Ğ": "g",
        "ğ": "g",
        "Ü": "u",
        "ü": "u",
        "Ö": "o",
        "ö": "o",
        "Ç": "c",
        "ç": "c",
    }
)


def tr_ascii_fold(text: str) -> str:
    """Fold Turkish and English strings consistently into ASCII-safe lowercase."""
    return (text or "").translate(_TR_FOLD_TABLE).lower().replace("\u0307", "")


_PURE_PS_RE = re.compile(r"^(?:p\.?\s*s\.?|problem\s+session|uygulama)(?:\s*\d+)?$")
_PURE_LAB_RE = re.compile(r"^(?:lab(?:oratory|oratuvar)?\.?)(?:\s*\d+)?$")
_CONT_PS_RE = re.compile(r"(?:^|\b)(?:p\.?\s*s\.?|problem\s+session|uygulama)(?:\b|\d|$)")
_CONT_LAB_RE = re.compile(r"(?:^|\b)(?:lab(?:oratory|oratuvar)?\.?)(?:\b|\d|$)")


def classify_session_type(
    raw_title: str | None, *, is_continuation: bool = False
) -> SessionType:
    """Classify a row's session kind at the parse boundary without substring false positives."""
    folded = " ".join(tr_ascii_fold(raw_title or "").split())
    if not folded:
        return SessionType.CLASS
    if _PURE_PS_RE.match(folded):
        return SessionType.PS
    if _PURE_LAB_RE.match(folded):
        return SessionType.LAB
    if is_continuation:
        if _CONT_PS_RE.search(folded):
            return SessionType.PS
        if _CONT_LAB_RE.search(folded):
            return SessionType.LAB
    return SessionType.CLASS


TWO_LETTER_DAYS: frozenset[str] = frozenset({"Th", "St", "Su"})
_TWO_LETTER_DAYS_MAP: dict[str, str] = {"th": "Th", "st": "St", "su": "Su"}
_SINGLE_LETTER_DAYS_MAP: dict[str, str] = {"m": "M", "t": "T", "w": "W", "f": "F"}
_NON_DAY_PLACEHOLDERS: frozenset[str] = frozenset({"N/A", "NA", "NONE", "-", "--"})


def parse_days(day_str: str | None) -> list[str]:
    """Parse days from schedule code using case-insensitive 2-character lookahead.

    Handles two-character day codes (Th, St, Su), single-character codes (M, T, W, F),
    and TBA designations while rejecting garbage punctuation or N/A placeholders.
    """
    if not day_str:
        return []

    cleaned = "".join(day_str.split())
    if not cleaned:
        return []

    upper = cleaned.upper()
    if upper == "TBA":
        return ["TBA"]
    if upper in _NON_DAY_PLACEHOLDERS:
        return []

    lowered = cleaned.lower()
    days: list[str] = []
    i = 0
    length = len(lowered)
    while i < length:
        if i + 1 < length and lowered[i : i + 2] in _TWO_LETTER_DAYS_MAP:
            days.append(_TWO_LETTER_DAYS_MAP[lowered[i : i + 2]])
            i += 2
            continue
        if lowered[i] in _SINGLE_LETTER_DAYS_MAP:
            days.append(_SINGLE_LETTER_DAYS_MAP[lowered[i]])
        i += 1
    return days


_VALID_SINGLE_HOURS: frozenset[str] = frozenset(str(h) for h in range(1, 10))
_VALID_DOUBLE_HOURS: frozenset[str] = frozenset(str(h) for h in range(10, 15))


def _candidate_hour_tokens(raw: str, pos: int) -> list[tuple[int, str]]:
    """Return valid 1-digit and 2-digit BUIS period tokens starting at `pos`."""
    candidates: list[tuple[int, str]] = []
    if raw[pos] in _VALID_SINGLE_HOURS:
        candidates.append((1, raw[pos]))
    if pos + 2 <= len(raw) and raw[pos : pos + 2] in _VALID_DOUBLE_HOURS:
        candidates.append((2, raw[pos : pos + 2]))
    return candidates


def _partition_hours(
    raw: str,
    num_slots: int,
    days: list[str] | None = None,
    *,
    require_same_day_increasing: bool = False,
) -> list[str] | None:
    """Partition concatenated period digits into `num_slots` valid BUIS periods (1..14).

    When `days` and `require_same_day_increasing=True` are provided, enforces strictly
    increasing hours within each contiguous same-day run (e.g. `MMMTTT` + `1211134` ->
    `['1', '2', '11', '1', '3', '4']`).
    """
    n = len(raw)
    enforce_mono = bool(require_same_day_increasing and days is not None and len(days) == num_slots)
    memo: dict[tuple[int, int, int], list[str] | None] = {}

    def _solve(pos: int, slot_idx: int, prev_hour: int) -> list[str] | None:
        remaining = num_slots - slot_idx
        rem_chars = n - pos
        if remaining == 0:
            return [] if rem_chars == 0 else None
        if rem_chars < remaining or rem_chars > remaining * 2:
            return None

        is_same_day = enforce_mono and slot_idx > 0 and days is not None and days[slot_idx] == days[slot_idx - 1]
        min_hour = prev_hour if is_same_day else 0
        key = (pos, slot_idx, min_hour)
        if key in memo:
            return memo[key]

        # Prefer single-digit (1..9) before two-digit (10..14) when ambiguous, preserving ascending-hour convention.
        for step, tok in _candidate_hour_tokens(raw, pos):
            val = int(tok)
            if enforce_mono and val <= min_hour:
                continue
            tail = _solve(pos + step, slot_idx + 1, val)
            if tail is not None:
                res = [tok, *tail]
                memo[key] = res
                return res
        memo[key] = None
        return None

    return _solve(0, 0, 0)


def _fallback_split_hours(raw: str, num_slots: int) -> list[str]:
    """Best-effort split when a raw hour digit string cannot be partitioned into 1..14."""
    num_2_digit = len(raw) - num_slots
    num_single_digit = max(0, num_slots - num_2_digit)
    res: list[str] = list(raw[:num_single_digit])
    remainder = raw[num_single_digit:]
    res.extend(remainder[i : i + 2] for i in range(0, len(remainder), 2))
    if len(res) < num_slots:
        res.extend([""] * (num_slots - len(res)))
    return res[:num_slots]


def parse_hours(
    hour_str: str | None, num_slots: int, days: list[str] | None = None
) -> list[str]:
    """Parse class hour periods from concatenated or space-separated strings.

    Partitions concatenated periods into valid BUIS slots (1..14). When `days` is
    provided, prefers a partition whose hours are strictly increasing within each
    contiguous same-day run without assuming monotonic ordering across different days
    (e.g., `MMMTTT` + `'1211134'` -> `['1', '2', '11', '1', '3', '4']`, and
    `'1078'` across `MWF` -> `['10', '7', '8']`).
    """
    if num_slots <= 0:
        return []

    cleaned = (hour_str or "").strip()
    if not cleaned:
        return [""] * num_slots

    if cleaned.upper() == "TBA":
        return ["TBA"] * num_slots

    tokens = cleaned.split()
    if len(tokens) == num_slots:
        return tokens

    raw = "".join(tokens)
    if len(raw) <= num_slots:
        return list(raw) + [""] * (num_slots - len(raw))

    if days is not None and len(days) == num_slots:
        partitioned = _partition_hours(raw, num_slots, days=days, require_same_day_increasing=True)
        if partitioned is not None:
            return partitioned
    partitioned = _partition_hours(raw, num_slots)
    if partitioned is not None:
        return partitioned

    return _fallback_split_hours(raw, num_slots)


_BLOCK_TAGS: frozenset[str] = frozenset({"div", "p", "li", "tr"})
_INLINE_WRAPPER_TAGS: frozenset[str] = frozenset({"span", "font", "a"})
_TEXT_SEP_RE = re.compile(r"(\||\n)")


class _RoomTokenAccumulator:
    """State machine accumulating positional room tokens while collapsing combined separators."""

    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.buf: list[str] = []
        self.has_nbsp_placeholder: bool = False
        self.was_delimited: bool = False
        self.last_sep: str | None = None

    def _has_started(self) -> bool:
        return bool(self.tokens or self.buf or self.has_nbsp_placeholder)

    def _flush(self) -> None:
        val = " ".join("".join(self.buf).split())
        self.tokens.append(val)
        self.buf.clear()
        self.has_nbsp_placeholder = False

    def emit_sep(self, kind: str) -> None:
        if not self._has_started():
            if kind != "pipe":
                return
            self._flush()
            self.was_delimited = True
            self.last_sep = "pipe"
            return
        if kind == "nl" and self.last_sep in ("br", "pipe", "block", "nl") and not self.buf and not self.has_nbsp_placeholder:
            return
        if kind == "br" and self.last_sep in ("pipe", "nl", "block") and not self.buf and not self.has_nbsp_placeholder:
            self.last_sep = "br"
            self.was_delimited = True
            return
        if kind == "pipe" and self.last_sep == "br" and not self.buf and not self.has_nbsp_placeholder:
            self.last_sep = "pipe"
            self.was_delimited = True
            return
        if kind == "block" and not self.buf and not self.has_nbsp_placeholder:
            return
        self._flush()
        if kind != "block" or len(self.tokens) > 1:
            self.was_delimited = True
        self.last_sep = kind

    def feed_text(self, raw: str) -> None:
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
        for part in _TEXT_SEP_RE.split(normalized):
            if not part:
                continue
            if part == "|":
                self.emit_sep("pipe")
            elif part == "\n":
                self.emit_sep("nl")
            else:
                self._feed_chunk(part)

    def _feed_chunk(self, chunk: str) -> None:
        has_nbsp = "\xa0" in chunk
        cleaned = chunk.replace("\xa0", " ")
        if cleaned.strip():
            self.buf.append(cleaned)
            self.has_nbsp_placeholder = False
            self.last_sep = None
        elif has_nbsp and not self.buf:
            self.has_nbsp_placeholder = True
            self.last_sep = None

    def walk(self, node: Tag | NavigableString) -> None:
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            self.feed_text(str(node))
            return
        name = (node.name or "").lower()
        if name == "br":
            self.emit_sep("br")
            return
        for child in node.children:
            if isinstance(child, (Tag, NavigableString)):
                self.walk(child)
        if name in _BLOCK_TAGS:
            self.emit_sep("block")

    def finalize(self) -> tuple[list[str], bool]:
        if self.buf or (self.has_nbsp_placeholder and self.was_delimited):
            self._flush()
        return self.tokens, self.was_delimited


def _extract_unseparated_inline_rooms(cell: Tag, num_slots: int) -> list[str] | None:
    """Handle cells containing N distinct inline wrappers (e.g. <span>A</span><span>B</span>) without separators."""
    child_rooms: list[str] = []
    for child in cell.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            if str(child).replace("\xa0", " ").strip():
                return None
            continue
        if isinstance(child, Tag) and (child.name or "").lower() in _INLINE_WRAPPER_TAGS:
            text = " ".join(child.get_text(" ", strip=True).replace("\xa0", " ").split())
            if text:
                child_rooms.append(text)
    return child_rooms if len(child_rooms) == num_slots else None


def extract_room_tokens(cell: Tag | None, num_slots: int) -> tuple[list[str], bool]:
    """Parse a Rooms <td> DOM directly into (tokens, was_delimited) without string-mangling."""
    if cell is None or num_slots <= 0:
        return [], False

    acc = _RoomTokenAccumulator()
    for child in cell.children:
        if isinstance(child, (Tag, NavigableString)):
            acc.walk(child)
    tokens, was_delimited = acc.finalize()

    if not was_delimited and num_slots > 1:
        inline_rooms = _extract_unseparated_inline_rooms(cell, num_slots)
        if inline_rooms is not None:
            return inline_rooms, True

    return tokens, was_delimited


def bind_rooms(
    tokens: list[str], num_slots: int, *, was_delimited: bool
) -> list[str]:
    """Bind extracted room tokens to `num_slots` without cross-day replication on delimited cells."""
    if num_slots <= 0:
        return []
    if not tokens or not any(tokens):
        return [""] * num_slots
    if len(tokens) == 1 and tokens[0].upper() == "TBA":
        return ["TBA"] * num_slots
    if not was_delimited and len(tokens) == 1 and tokens[0]:
        return [tokens[0]] * num_slots
    if len(tokens) < num_slots:
        return tokens + [""] * (num_slots - len(tokens))
    return tokens[:num_slots]


def parse_rooms(room_raw: str | None, num_slots: int) -> list[str]:
    """Parse classroom codes from raw delimited text, handling CRLF, entities, and single-room replication."""
    if num_slots <= 0:
        return []
    if not room_raw:
        return [""] * num_slots

    normalized = room_raw.replace("&nbsp;", "\xa0")
    acc = _RoomTokenAccumulator()
    acc.feed_text(normalized)
    tokens, was_delimited = acc.finalize()
    return bind_rooms(tokens, num_slots, was_delimited=was_delimited)


def build_slots(
    *,
    day_str: str | None,
    hour_str: str | None,
    room_raw: str | None = None,
    room_cell: Tag | None = None,
    slot_title: str | None = None,
    instructor: str | None = None,
    session_type: SessionType = SessionType.CLASS,
    start_order: int = 0,
) -> list[CourseSlot]:
    """Tokenize day, hour, and room inputs into typed, ordered CourseSlot domain models."""
    days = parse_days(day_str)
    if not days:
        if (day_str and day_str.strip().upper() == "TBA") or (
            hour_str and hour_str.strip().upper() == "TBA"
        ):
            days = ["TBA"]
        else:
            return []

    num_slots = len(days)
    hours = parse_hours(hour_str, num_slots, days=days)
    if room_cell is not None:
        tokens, was_delimited = extract_room_tokens(room_cell, num_slots)
        rooms = bind_rooms(tokens, num_slots, was_delimited=was_delimited)
    else:
        rooms = parse_rooms(room_raw, num_slots)

    return [
        CourseSlot(
            day=d,
            hour=h,
            room=r,
            session_type=session_type,
            slot_order=start_order + idx,
            slot_title=slot_title,
            instructor=instructor,
        )
        for idx, (d, h, r) in enumerate(zip(days, hours, rooms))
    ]
