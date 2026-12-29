from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

# Strip bidi/BOM marks without touching Private Use Area suit icons (\U000f0001-\U000f0004).
_BIDI_CONTROL_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_WHITESPACE_RE = re.compile(r"[\s\xa0]+")

_CHALLENGE_PREFIX_RE = re.compile(r"^challenge\s+\d+\s*:\s*", re.IGNORECASE)
_FROM_BOARD_RE = re.compile(r"\s+from\s+the\s+board\.?$", re.IGNORECASE)
_IN_DEALS_RE = re.compile(r"\s+in\s+(\d+)\s+deals?\.?$", re.IGNORECASE)
_IN_MOVES_RE = re.compile(
    r"\s+in\s+(\d+)\s+moves?(?:\s+or\s+(?:less|fewer))?\.?$",
    re.IGNORECASE,
)

_SOLVE_DECK_RE = re.compile(r"^solve\s+the\s+deck$", re.IGNORECASE)
_CLEAR_BOARDS_RE = re.compile(r"^clear\s+(\d+)\s+boards?$", re.IGNORECASE)
_CLEAR_SUIT_ICON_CARD_RE = re.compile(
    r"^clear\s+the\s+([a-z0-9]+)\s*([\U000f0001-\U000f0004])$",
    re.IGNORECASE,
)
_CLEAR_SUIT_WORD_CARD_RE = re.compile(
    r"^clear\s+the\s+([a-z0-9]+)\s+of\s+(clubs?|diamonds?|hearts?|spades?)$",
    re.IGNORECASE,
)
_CLEAR_RANK_COUNT_RE = re.compile(r"^clear\s+(\d+)\s+([a-z0-9]+)$", re.IGNORECASE)
_COMPLETE_STACKS_RE = re.compile(r"^complete\s+(\d+)\s+stacks?$", re.IGNORECASE)
_EARN_SCORE_RE = re.compile(r"^earn\s+a\s+score\s+of\s+([\d,]+)$", re.IGNORECASE)
_SCORE_PROGRESS_RE = re.compile(r"^\s*([\d,]+)\s*/\s*([\d,]+)\s*$")

SUIT_ICON_MAP: dict[str, str] = {
    "\U000f0001": "c",  # Clubs
    "\U000f0002": "d",  # Diamonds
    "\U000f0003": "h",  # Hearts
    "\U000f0004": "s",  # Spades
}

SUIT_WORD_MAP: dict[str, str] = {
    "club": "c",
    "clubs": "c",
    "diamond": "d",
    "diamonds": "d",
    "heart": "h",
    "hearts": "h",
    "spade": "s",
    "spades": "s",
}

RANK_MAP: dict[str, int] = {
    "1": 1, "a": 1, "ace": 1, "aces": 1,
    "2": 2, "two": 2, "twos": 2,
    "3": 3, "three": 3, "threes": 3,
    "4": 4, "four": 4, "fours": 4,
    "5": 5, "five": 5, "fives": 5,
    "6": 6, "six": 6, "sixes": 6,
    "7": 7, "seven": 7, "sevens": 7,
    "8": 8, "eight": 8, "eights": 8,
    "9": 9, "nine": 9, "nines": 9,
    "10": 10, "ten": 10, "tens": 10,
    "11": 11, "j": 11, "jack": 11, "jacks": 11,
    "12": 12, "q": 12, "queen": 12, "queens": 12,
    "13": 13, "k": 13, "king": 13, "kings": 13,
}


class ObjectiveParseError(ValueError):
    """Raised when a Microsoft Solitaire objective string cannot be parsed."""


class ObjectiveKind(str, Enum):
    BOARDS = "boards"
    CARD = "card"
    CARDS = "cards"
    STACKS = "stacks"
    SCORE = "score"


@dataclass(frozen=True)
class ParsedObjective:
    kind: ObjectiveKind
    raw_text: str
    boards: int | None = None
    card: int | None = None
    suit: str | None = None
    count: int | None = None
    stacks: int | None = None
    target_score: int | None = None
    moves: int | None = None
    deals: int | None = None

    @property
    def needs_board_start_score(self) -> bool:
        return self.kind == ObjectiveKind.SCORE

    def to_api_command(self, *, start_score: int = 0) -> str:
        if self.kind == ObjectiveKind.BOARDS and self.boards is not None:
            cmd = f"challenge boards {self.boards}"
        elif self.kind == ObjectiveKind.CARD and self.card is not None and self.suit:
            cmd = f"challenge card {self.card} {self.suit}"
        elif self.kind == ObjectiveKind.CARDS and self.count is not None and self.card is not None:
            cmd = f"challenge cards {self.count} {self.card}"
        elif self.kind == ObjectiveKind.STACKS and self.stacks is not None:
            cmd = f"challenge stacks {self.stacks}"
        elif self.kind == ObjectiveKind.SCORE and self.target_score is not None:
            cmd = f"challenge score {start_score} {self.target_score}"
        else:
            raise ObjectiveParseError(f"Incomplete objective fields: {self!r}")

        return cmd if self.moves is None else f"{cmd} {self.moves}"

    def apply_to_client(self, client: Any, *, start_score: int = 0) -> Any:
        """Send the matching SolvitaireClient challenge objective command."""
        if self.kind == ObjectiveKind.BOARDS and self.boards is not None:
            return client.challenge_boards(self.boards, moves=self.moves)
        if self.kind == ObjectiveKind.CARD and self.card is not None and self.suit:
            return client.challenge_card(self.card, self.suit, moves=self.moves)
        if self.kind == ObjectiveKind.CARDS and self.count is not None and self.card is not None:
            return client.challenge_cards(self.count, self.card, moves=self.moves)
        if self.kind == ObjectiveKind.STACKS and self.stacks is not None:
            return client.challenge_stacks(self.stacks, moves=self.moves)
        if self.kind == ObjectiveKind.SCORE and self.target_score is not None:
            return client.challenge_score(start_score, self.target_score, moves=self.moves)
        raise ObjectiveParseError(f"Incomplete objective fields: {self!r}")


def clean_ui_text(text: str) -> str:
    """Remove bidi/BOM markers and normalize spaces while preserving suit icons."""
    without_bidi = _BIDI_CONTROL_RE.sub("", text)
    return _WHITESPACE_RE.sub(" ", without_bidi).strip()


def _parse_int_with_commas(raw: str) -> int:
    return int(raw.replace(",", ""))


def _parse_rank_token(token: str) -> int | None:
    return RANK_MAP.get(token.strip().lower())


def _strip_trailing_qualifiers(text: str) -> tuple[str, int | None, int | None]:
    core = text.strip().rstrip(".").strip()
    deals: int | None = None
    moves: int | None = None

    while True:
        match_board = _FROM_BOARD_RE.search(core)
        if match_board:
            core = core[: match_board.start()].strip()
            continue

        match_deals = _IN_DEALS_RE.search(core)
        if match_deals:
            deals = int(match_deals.group(1))
            core = core[: match_deals.start()].strip()
            continue

        match_moves = _IN_MOVES_RE.search(core)
        if match_moves:
            moves = int(match_moves.group(1))
            core = core[: match_moves.start()].strip()
            continue

        break

    return core.rstrip(".").strip(), deals, moves


def parse_score_progress(txt_score: str) -> tuple[int, int] | None:
    """Parse '<current>/<target>' (e.g. '500/700' or '0/4') from titleBarContent."""
    cleaned = clean_ui_text(txt_score)
    match = _SCORE_PROGRESS_RE.match(cleaned)
    if not match:
        return None
    return _parse_int_with_commas(match.group(1)), _parse_int_with_commas(match.group(2))


def parse_objective(raw_goal_text: str) -> ParsedObjective:
    """Parse a Microsoft Solitaire challenge objective string into a structured command."""
    cleaned = clean_ui_text(raw_goal_text)
    if not cleaned:
        raise ObjectiveParseError("Objective text is empty.")

    without_prefix = _CHALLENGE_PREFIX_RE.sub("", cleaned).strip()
    core, deals, moves = _strip_trailing_qualifiers(without_prefix)

    if _SOLVE_DECK_RE.match(core):
        return ParsedObjective(
            kind=ObjectiveKind.BOARDS,
            raw_text=cleaned,
            boards=1,
            deals=deals,
            moves=moves,
        )

    match_boards = _CLEAR_BOARDS_RE.match(core)
    if match_boards:
        return ParsedObjective(
            kind=ObjectiveKind.BOARDS,
            raw_text=cleaned,
            boards=int(match_boards.group(1)),
            deals=deals,
            moves=moves,
        )

    match_icon_card = _CLEAR_SUIT_ICON_CARD_RE.match(core)
    if match_icon_card:
        rank = _parse_rank_token(match_icon_card.group(1))
        suit = SUIT_ICON_MAP.get(match_icon_card.group(2))
        if rank is not None and suit is not None:
            return ParsedObjective(
                kind=ObjectiveKind.CARD,
                raw_text=cleaned,
                card=rank,
                suit=suit,
                deals=deals,
                moves=moves,
            )

    match_word_card = _CLEAR_SUIT_WORD_CARD_RE.match(core)
    if match_word_card:
        rank = _parse_rank_token(match_word_card.group(1))
        suit = SUIT_WORD_MAP.get(match_word_card.group(2).lower())
        if rank is not None and suit is not None:
            return ParsedObjective(
                kind=ObjectiveKind.CARD,
                raw_text=cleaned,
                card=rank,
                suit=suit,
                deals=deals,
                moves=moves,
            )

    match_cards = _CLEAR_RANK_COUNT_RE.match(core)
    if match_cards:
        rank = _parse_rank_token(match_cards.group(2))
        if rank is not None:
            return ParsedObjective(
                kind=ObjectiveKind.CARDS,
                raw_text=cleaned,
                count=int(match_cards.group(1)),
                card=rank,
                deals=deals,
                moves=moves,
            )

    match_stacks = _COMPLETE_STACKS_RE.match(core)
    if match_stacks:
        return ParsedObjective(
            kind=ObjectiveKind.STACKS,
            raw_text=cleaned,
            stacks=int(match_stacks.group(1)),
            deals=deals,
            moves=moves,
        )

    match_score = _EARN_SCORE_RE.match(core)
    if match_score:
        return ParsedObjective(
            kind=ObjectiveKind.SCORE,
            raw_text=cleaned,
            target_score=_parse_int_with_commas(match_score.group(1)),
            deals=deals,
            moves=moves,
        )

    raise ObjectiveParseError(f"Unrecognized challenge objective: {cleaned!r}")


def _run_self_test() -> None:
    samples: list[tuple[str, int, str]] = [
        ("Solve the deck", 0, "challenge boards 1"),
        ("Clear 1 board in 1 deal", 0, "challenge boards 1"),
        ("Clear the 5\U000f0001 from the board", 0, "challenge card 5 c"),
        ("Clear the K\U000f0002 from the board", 0, "challenge card 13 d"),
        ("Clear the A\U000f0003 in 1 deal", 0, "challenge card 1 h"),
        ("Clear the 10\U000f0004 from the board", 0, "challenge card 10 s"),
        ("Clear 4 Fives from the board", 0, "challenge cards 4 5"),
        ("Clear 6 Nines in 1 deal", 0, "challenge cards 6 9"),
        ("Challenge 7: Clear 12 Fours in 1 deal", 0, "challenge cards 12 4"),
        ("Complete 4 stacks", 0, "challenge stacks 4"),
        ("Complete 4 stacks.", 0, "challenge stacks 4"),
        ("Earn a score of 700", 500, "challenge score 500 700"),
        ("Earn a score of 32,000", 500, "challenge score 500 32000"),
        ("Earn a score of 32,000 in 40 moves", 500, "challenge score 500 32000 40"),
    ]
    for raw, start_score, expected in samples:
        parsed = parse_objective(raw)
        actual = parsed.to_api_command(start_score=start_score)
        assert actual == expected, f"{raw!r}: expected {expected!r}, got {actual!r}"
        print(f"[OK] {raw!r} -> {actual} (deals={parsed.deals}, moves={parsed.moves})")

    assert parse_score_progress("500/700") == (500, 700)
    assert parse_score_progress("500/32,000") == (500, 32000)
    assert parse_score_progress("0/4") == (0, 4)
    print("[OK] parse_score_progress checks passed.")


if __name__ == "__main__":
    _run_self_test()
    