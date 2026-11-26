"""Slot tokenizer: day lookahead, hour algebraic partition, and room replication/padding."""

from boun_scrape.domain.models import CourseSlot

TWO_LETTER_DAYS: frozenset[str] = frozenset({"Th", "St", "Su"})


def parse_days(day_str: str | None) -> list[str]:
    """Parse days from schedule code using 2-character lookahead.

    Handles two-character day codes (Th, St, Su), single-character codes (M, T, W, F),
    and TBA designations.
    """
    if not day_str:
        return []

    cleaned = day_str.strip()
    if not cleaned:
        return []

    if cleaned == "TBA":
        return ["TBA"]

    # Remove inner whitespace if present (e.g. "M W F")
    cleaned = "".join(cleaned.split())
    if cleaned == "TBA":
        return ["TBA"]

    days: list[str] = []
    i = 0
    length = len(cleaned)
    while i < length:
        if i + 1 < length and cleaned[i : i + 2] in TWO_LETTER_DAYS:
            days.append(cleaned[i : i + 2])
            i += 2
        else:
            days.append(cleaned[i])
            i += 1
    return days


_VALID_SINGLE_HOURS: frozenset[str] = frozenset(str(h) for h in range(1, 10))
_VALID_DOUBLE_HOURS: frozenset[str] = frozenset(str(h) for h in range(10, 15))


def _partition_hours(raw: str, num_slots: int) -> list[str] | None:
    """Partition concatenated period digits into `num_slots` valid BUIS periods (1..14)."""
    n = len(raw)
    memo: dict[tuple[int, int], list[str] | None] = {}

    def _solve(pos: int, remaining: int) -> list[str] | None:
        key = (pos, remaining)
        if key in memo:
            return memo[key]
        rem_chars = n - pos
        if remaining == 0:
            return [] if rem_chars == 0 else None
        if rem_chars < remaining or rem_chars > remaining * 2:
            memo[key] = None
            return None

        # Prefer single-digit (1..9) before two-digit (10..14) when ambiguous, preserving ascending-hour convention.
        if raw[pos] in _VALID_SINGLE_HOURS:
            tail = _solve(pos + 1, remaining - 1)
            if tail is not None:
                res = [raw[pos], *tail]
                memo[key] = res
                return res
        if pos + 2 <= n and raw[pos : pos + 2] in _VALID_DOUBLE_HOURS:
            tail = _solve(pos + 2, remaining - 1)
            if tail is not None:
                res = [raw[pos : pos + 2], *tail]
                memo[key] = res
                return res
        memo[key] = None
        return None

    return _solve(0, num_slots)


def parse_hours(hour_str: str | None, num_slots: int) -> list[str]:
    """Parse class hour periods from concatenated or space-separated strings.

    Partitions concatenated periods into valid BUIS slots (1..14) without assuming
    monotonic hour ordering across multi-day rows (e.g., '1078' for 3 slots -> ['10', '7', '8']).
    """
    if num_slots <= 0:
        return []

    if not hour_str:
        return [""] * num_slots

    cleaned = hour_str.strip()
    if not cleaned:
        return [""] * num_slots

    if cleaned == "TBA":
        return ["TBA"] * num_slots

    tokens = cleaned.split()
    if len(tokens) == num_slots:
        return tokens

    raw = "".join(tokens)
    if len(raw) == num_slots:
        return list(raw)

    if len(raw) < num_slots:
        return list(raw) + [""] * (num_slots - len(raw))

    partitioned = _partition_hours(raw, num_slots)
    if partitioned is not None:
        return partitioned

    num_2_digit = len(raw) - num_slots
    num_single_digit = max(0, num_slots - num_2_digit)
    res: list[str] = list(raw[:num_single_digit])
    remainder = raw[num_single_digit:]
    res.extend(remainder[i : i + 2] for i in range(0, len(remainder), 2))
    if len(res) < num_slots:
        res.extend([""] * (num_slots - len(res)))
    return res[:num_slots]


def _split_room_parts(cleaned: str) -> list[str]:
    """Split raw cleaned room text on delimiters preserving positional blanks."""
    if "|" not in cleaned and "\n" not in cleaned and "\r" not in cleaned:
        return [cleaned]
    raw_parts = cleaned.replace("\r", "|").replace("\n", "|").split("|")
    return [p.strip() for p in raw_parts]


def parse_rooms(room_raw: str | None, num_slots: int) -> list[str]:
    """Parse classroom codes, handling delimiters, HTML entities, and single-room replication.

    Preserves positional blanks for delimited multi-slot cells so forward-filling happens
    strictly within contiguous same-day/same-session blocks rather than across days.
    """
    if num_slots <= 0:
        return []
    if not room_raw:
        return [""] * num_slots

    cleaned = room_raw.replace("&nbsp;", " ").strip()
    if not cleaned:
        return [""] * num_slots
    if cleaned == "TBA":
        return ["TBA"] * num_slots

    parts = _split_room_parts(cleaned)
    if not any(parts):
        return [""] * num_slots
    if len(parts) == 1 and num_slots > 1 and parts[0]:
        return parts * num_slots

    if len(parts) < num_slots:
        return parts + [""] * (num_slots - len(parts))
    return parts[:num_slots]


def build_slots(
    *,
    day_str: str | None,
    hour_str: str | None,
    room_raw: str | None,
    slot_title: str | None = None,
    instructor: str | None = None,
) -> list[CourseSlot]:
    """Tokenize day, hour, and room strings into CourseSlot domain models."""
    days = parse_days(day_str)
    if not days:
        if (day_str and day_str.strip() == "TBA") or (
            hour_str and hour_str.strip() == "TBA"
        ):
            days = ["TBA"]
        else:
            return []

    num_slots = len(days)
    hours = parse_hours(hour_str, num_slots)
    rooms = parse_rooms(room_raw, num_slots)

    return [
        CourseSlot(
            day=d,
            hour=h,
            room=r,
            slot_title=slot_title,
            instructor=instructor,
        )
        for d, h, r in zip(days, hours, rooms)
    ]
