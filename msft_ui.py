from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any, Callable, Iterator

from pywinauto import Desktop

from objective_parser import clean_ui_text, parse_score_progress

DEFAULT_WINDOW_TITLE = "Solitaire & Casual Games"
WINDOW_CLASS_NAME = "ApplicationFrameWindow"
CORE_WINDOW_CLASS_NAME = "Windows.UI.Core.CoreWindow"
DEFAULT_ACTIVATION_MODE = "click_input"  # "click_input" or "invoke"

_CELL_ID_RE = re.compile(r"^cell_(\d+)_(\d+)_4$")
_DAILY_BUTTON_ID_RE = re.compile(r"^challenge_button_(\d+)_4$")
_EVENT_TILE_ID_RE = re.compile(r"^challenge_tile_(\d+)$")
_PROGRESS_RATIO_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
_EVENT_COMPLETE_RE = re.compile(r"Challenges Completed:\s*(\d+)\s+of\s+(\d+)", re.IGNORECASE)
_EVENT_CHALLENGE_NUM_RE = re.compile(r"^Challenge\s+#(\d+)$", re.IGNORECASE)
_TILE_NAME_RE = re.compile(
    r"^(Klondike|Spider|FreeCell|Pyramid|TriPeaks)\s+"
    r"(.+?),\s*"
    r"([A-Za-z]+)\s+difficulty,\s*"
    r"(already completed|not completed)",
    re.IGNORECASE,
)


def _restore_and_focus_window(win: Any, core: Any | None = None) -> None:
    """Restore a minimized UWP frame and push focus to the outer and inner windows."""
    try:
        if win.is_minimized():
            win.restore()
            time.sleep(0.15)
    except Exception:
        pass
    try:
        win.set_focus()
    except Exception:
        pass
    if core is not None:
        try:
            core.set_focus()
        except Exception:
            pass


def _activate_control(
    ctrl: Any,
    label: str,
    *,
    mode: str = DEFAULT_ACTIVATION_MODE,
) -> str:
    """Activate an enabled UIA control via mouse click or UIA Invoke."""
    if mode == "click_input":
        _click_element_input(ctrl, label)
        return "click_input"
    if mode == "invoke":
        _invoke_element(ctrl, label)
        return "invoke"
    raise ValueError(
        f"Unsupported activation mode: {mode!r} (expected 'click_input' or 'invoke')."
    )


class SolitaireUIError(RuntimeError):
    """Raised when an expected Solitaire UI element or screen state is missing."""


class ScreenState(str, Enum):
    LEVEL_UP = "LEVEL_UP"
    REWARD_UNLOCKED = "REWARD_UNLOCKED"
    WIN_SCREEN = "WIN_SCREEN"
    CHALLENGE_OBJECTIVE = "CHALLENGE_OBJECTIVE"
    EVENT_CHALLENGE_LIST = "EVENT_CHALLENGE_LIST"
    EVENT_AWARD = "EVENT_AWARD"
    END_GAME_CONFIRM = "END_GAME_CONFIRM"
    DAILY_CALENDAR = "DAILY_CALENDAR"
    DAILY_DAY = "DAILY_DAY"
    EVENTS_HUB = "EVENTS_HUB"
    IN_GAME = "IN_GAME"
    UNKNOWN = "UNKNOWN"


_REWARD_UNLOCKED_AUTO_IDS = frozenset(
    {
        "text_title",
        "text_awards_earned",
        "text_reward_name",
        "button_1",
        "button_2",
    }
)
_REWARD_DISMISS_LABELS = (
    "no thanks",
    "not now",
    "later",
    "skip",
    "cancel",
    "dismiss",
    "close",
)
_REWARD_APPLY_LABELS = ("apply", "equip", "use now")
_POST_WIN_HUB_STATES = frozenset(
    {
        ScreenState.DAILY_DAY,
        ScreenState.DAILY_CALENDAR,
        ScreenState.EVENTS_HUB,
        ScreenState.EVENT_CHALLENGE_LIST,
        ScreenState.EVENT_AWARD,
    }
)


@dataclass(frozen=True)
class CalendarDay:
    day: int
    row: int
    col: int
    auto_id: str
    cell_date: date
    completed: int
    total: int
    is_future: bool
    is_completed: bool
    element: Any


@dataclass(frozen=True)
class ChallengeTile:
    index: int
    auto_id: str
    raw_name: str
    game_mode: str
    challenge_type: str
    difficulty: str
    is_completed: bool
    label_number: int | None
    element: Any


@dataclass(frozen=True)
class ChallengeObjectiveInfo:
    game_mode: str
    goal_text: str
    difficulty: str | None
    rewards: tuple[str, ...]


@dataclass(frozen=True)
class GameHudInfo:
    objective_label: str
    score_text: str
    difficulty: str
    xp_text: str
    score_current: int | None
    score_target: int | None


@dataclass(frozen=True)
class EventHubInfo:
    title: str
    timer_text: str
    completed: int | None
    total: int | None
    current_challenge_num: int | None


@dataclass(frozen=True)
class WinScreenInfo:
    title: str
    goal_text: str
    level_number: int | None
    stats: dict[str, str]
    has_continue_button: bool
    has_skip_prompt: bool


def _safe_attr(obj: Any, attr: str) -> str:
    try:
        value = getattr(obj, attr, "")
        return "" if value is None else str(value)
    except Exception:
        return ""


def _safe_name(ctrl: Any) -> str:
    return _safe_attr(ctrl.element_info, "name")


def _safe_auto_id(ctrl: Any) -> str:
    return _safe_attr(ctrl.element_info, "automation_id")


def _safe_class(ctrl: Any) -> str:
    return _safe_attr(ctrl.element_info, "class_name")


def _safe_enabled(ctrl: Any) -> bool:
    try:
        return bool(ctrl.is_enabled())
    except Exception:
        return False


def _get_runtime_id(ctrl: Any) -> tuple[int, ...] | None:
    try:
        rid = ctrl.element_info.runtime_id
        if rid is not None:
            return tuple(int(item) for item in rid)
    except Exception:
        return None
    return None


def _iter_elements(
    root: Any,
    *,
    max_depth: int = 12,
    skip_webview: bool = True,
) -> Iterator[Any]:
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited: set[tuple[int, ...]] = set()

    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            continue
        if skip_webview and _safe_class(node) == "Chrome_WidgetWin_1":
            continue

        rid = _get_runtime_id(node)
        if rid is not None:
            if rid in visited:
                continue
            visited.add(rid)

        yield node
        if depth == max_depth:
            continue
        try:
            children = node.children()
        except Exception:
            continue
        for child in reversed(children):
            stack.append((child, depth + 1))


def _find_first(
    root: Any,
    predicate: Callable[[Any], bool],
    *,
    max_depth: int = 10,
) -> Any | None:
    for node in _iter_elements(root, max_depth=max_depth, skip_webview=True):
        if predicate(node):
            return node
    return None


def _find_all(
    root: Any,
    predicate: Callable[[Any], bool],
    *,
    max_depth: int = 10,
) -> list[Any]:
    return [
        node
        for node in _iter_elements(root, max_depth=max_depth, skip_webview=True)
        if predicate(node)
    ]


def _find_by_auto_id(root: Any, auto_id: str, *, max_depth: int = 10) -> Any | None:
    return _find_first(root, lambda node: _safe_auto_id(node) == auto_id, max_depth=max_depth)


def _find_all_by_auto_id(root: Any, auto_id: str, *, max_depth: int = 10) -> list[Any]:
    return _find_all(root, lambda node: _safe_auto_id(node) == auto_id, max_depth=max_depth)


def _invoke_element(ctrl: Any, label: str) -> None:
    if not _safe_enabled(ctrl):
        raise SolitaireUIError(f"Control {label!r} is disabled and cannot be invoked.")
    try:
        iface = ctrl.iface_invoke
    except Exception:
        iface = None

    if iface is not None:
        iface.Invoke()
        return

    try:
        ctrl.invoke()
    except Exception as exc:
        raise SolitaireUIError(f"Control {label!r} does not support UIA Invoke.") from exc


def _parse_challenge_tile_name(raw_name: str) -> tuple[str, str, str, bool]:
    cleaned = clean_ui_text(raw_name)
    match = _TILE_NAME_RE.match(cleaned)
    if not match:
        return "", "", "", ("already completed" in cleaned.lower())
    game_mode = match.group(1)
    challenge_type = match.group(2).strip()
    difficulty = match.group(3).strip()
    is_completed = match.group(4).lower() == "already completed"
    return game_mode, challenge_type, difficulty, is_completed


def _parse_calendar_month_year(raw_text: str) -> tuple[int, int]:
    cleaned = clean_ui_text(raw_text)
    try:
        parsed = datetime.strptime(cleaned, "%B %Y")
    except ValueError as exc:
        raise SolitaireUIError(f"Could not parse calendar month/year from {raw_text!r}.") from exc
    return parsed.year, parsed.month


def _build_calendar_day(
    btn: Any,
    year: int,
    month: int,
    today: date,
) -> CalendarDay | None:
    auto_id = _safe_auto_id(btn)
    id_match = _CELL_ID_RE.match(auto_id)
    if not id_match:
        return None
    row, col = int(id_match.group(1)), int(id_match.group(2))

    day_node = _find_by_auto_id(btn, "day", max_depth=2)
    day_raw = clean_ui_text(_safe_name(day_node)) if day_node is not None else ""
    if not day_raw.isdigit():
        name_head = clean_ui_text(_safe_name(btn)).split(",", 1)[0].strip()
        if not name_head.isdigit():
            return None
        day_num = int(name_head)
    else:
        day_num = int(day_raw)

    cell_date = date(year, month, day_num)
    if cell_date > today:
        return CalendarDay(
            day=day_num,
            row=row,
            col=col,
            auto_id=auto_id,
            cell_date=cell_date,
            completed=0,
            total=5,
            is_future=True,
            is_completed=False,
            element=btn,
        )

    progress_node = _find_by_auto_id(btn, "progressText", max_depth=2)
    progress_raw = clean_ui_text(_safe_name(progress_node)) if progress_node is not None else ""
    ratio_match = _PROGRESS_RATIO_RE.search(progress_raw)
    if ratio_match:
        completed, total = int(ratio_match.group(1)), int(ratio_match.group(2))
        is_completed = completed >= total
    else:
        # Past/today cells omit progressText only once all 5 challenges are complete.
        completed, total, is_completed = 5, 5, True

    return CalendarDay(
        day=day_num,
        row=row,
        col=col,
        auto_id=auto_id,
        cell_date=cell_date,
        completed=completed,
        total=total,
        is_future=False,
        is_completed=is_completed,
        element=btn,
    )


def _has_dealt_cards(core: Any) -> bool:
    for node in _iter_elements(core, max_depth=6, skip_webview=True):
        auto_id = _safe_auto_id(node)
        if auto_id.startswith("Card_"):
            return True
        if auto_id.startswith("Pile_"):
            name = clean_ui_text(_safe_name(node)).lower()
            if name and "empty" not in name:
                return True
    return False


def _is_event_award_panel(panel: Any) -> bool:
    """Distinguish Event Award popups from the challenge picker sharing content_layout_selector_0."""
    if _find_by_auto_id(panel, "button_ok", max_depth=3) is None:
        return False
    return _find_by_auto_id(panel, "button_close_2", max_depth=3) is None


def _event_award_signature(panel: Any) -> tuple[tuple[int, ...] | None, str]:
    title_node = _find_by_auto_id(panel, "text_title", max_depth=2)
    title = clean_ui_text(_safe_name(title_node)) if title_node is not None else ""
    return _get_runtime_id(panel), title


def _find_reward_unlocked_controls(core: Any) -> dict[str, Any] | None:
    """Return top-level controls for the 'Reward Unlocked!' overlay when visible."""
    try:
        top_children = core.children()
    except Exception:
        return None

    controls: dict[str, Any] = {}
    for child in top_children:
        aid = _safe_auto_id(child)
        if aid in _REWARD_UNLOCKED_AUTO_IDS:
            controls.setdefault(aid, child)

    title_node = controls.get("text_title")
    if title_node is None:
        return None
    if "reward unlocked" not in clean_ui_text(_safe_name(title_node)).lower():
        return None

    if controls.get("text_awards_earned") is None and controls.get("text_reward_name") is None:
        return None
    if controls.get("button_2") is None and controls.get("button_1") is None:
        return None
    return controls


def _reward_unlocked_signature(controls: dict[str, Any]) -> tuple[str, str, str]:
    """Build a content signature so back-to-back reward popups are distinguishable."""

    def _text(auto_id: str) -> str:
        node = controls.get(auto_id)
        return clean_ui_text(_safe_name(node)) if node is not None else ""

    return (
        _text("text_title"),
        _text("text_awards_earned"),
        _text("text_reward_name"),
    )


def _find_reward_dismiss_button(controls: dict[str, Any]) -> tuple[Any | None, str]:
    """Select the dismiss button ('No Thanks' / secondary) and avoid clicking 'Apply'."""
    btn2 = controls.get("button_2")
    btn1 = controls.get("button_1")
    for btn in (btn2, btn1):
        if btn is None:
            continue
        label = clean_ui_text(_safe_name(btn))
        if any(token in label.lower() for token in _REWARD_DISMISS_LABELS):
            return btn, label

    if btn2 is not None:
        label = clean_ui_text(_safe_name(btn2))
        return btn2, label or "button_2"

    if btn1 is not None:
        label = clean_ui_text(_safe_name(btn1))
        if not any(token in label.lower() for token in _REWARD_APPLY_LABELS):
            return btn1, label or "button_1"

    return None, ""


def _empty_win_screen_info() -> WinScreenInfo:
    return WinScreenInfo(
        title="",
        goal_text="",
        level_number=None,
        stats={},
        has_continue_button=False,
        has_skip_prompt=False,
    )


def _record_state_transition(
    seen_states: list[str],
    state: ScreenState,
    *,
    limit: int = 12,
) -> None:
    label = state.value
    if not seen_states or seen_states[-1] != label:
        if len(seen_states) < limit:
            seen_states.append(label)


def _is_same_event_award(
    current_sig: tuple[tuple[int, ...] | None, str],
    previous_sig: tuple[tuple[int, ...] | None, str],
) -> bool:
    prev_rid, prev_title = previous_sig
    curr_rid, curr_title = current_sig
    if prev_rid is not None and curr_rid is not None and curr_rid != prev_rid:
        return False
    if prev_title and curr_title and curr_title != prev_title:
        return False
    return True


def _find_end_game_confirm_button(core: Any) -> Any | None:
    """Return btn_confirm when the 'Do you want to end your game?' dialog is visible."""
    confirm_btn = _find_by_auto_id(core, "btn_confirm", max_depth=2)
    if confirm_btn is None:
        return None
    if _find_by_auto_id(core, "btn_cancel", max_depth=2) is None:
        return None
    btn_name = clean_ui_text(_safe_name(confirm_btn)).lower()
    if btn_name and "end game" not in btn_name:
        return None
    return confirm_btn


def _is_end_game_confirm_visible(core: Any) -> bool:
    return _find_end_game_confirm_button(core) is not None


def _find_core_window_child(win: Any) -> Any | None:
    """Return the UWP CoreWindow child inside an ApplicationFrameWindow."""
    try:
        for child in win.children():
            if _safe_class(child) == CORE_WINDOW_CLASS_NAME:
                return child
    except Exception:
        return None
    return None


def _find_in_game_back_button(core: Any) -> Any | None:
    """Return the in-game title-bar Back button (button_back_1)."""
    bar = _find_by_auto_id(core, "titleBarContent", max_depth=2)
    if bar is None:
        return None
    return _find_by_auto_id(bar, "button_back_1", max_depth=2)


def _find_calendar_day_element(core: Any, auto_id: str) -> Any | None:
    """Locate a calendar day cell button by AutoId inside the calendar content panel."""
    content = _find_by_auto_id(core, "content_tab_content_3", max_depth=4)
    if content is None:
        return None
    return _find_by_auto_id(content, auto_id, max_depth=3)


def _click_element_input(ctrl: Any, label: str) -> None:
    """Send a mouse click to the center of an enabled UIA element with valid bounds."""
    if not _safe_enabled(ctrl):
        raise SolitaireUIError(f"Control {label!r} is disabled and cannot be clicked.")
    try:
        rect = ctrl.rectangle()
    except Exception as exc:
        raise SolitaireUIError(f"Could not read bounds for control {label!r}.") from exc
    if rect.width() <= 0 or rect.height() <= 0:
        raise SolitaireUIError(
            f"Control {label!r} has empty bounds ({rect}) and cannot be clicked."
        )
    try:
        ctrl.click_input()
    except Exception as exc:
        raise SolitaireUIError(f"Mouse click failed for control {label!r}.") from exc


class SolitaireUI:
    """Object-based UI Automation controller for Microsoft Solitaire Collection."""

    def __init__(
        self,
        window_title: str = DEFAULT_WINDOW_TITLE,
        *,
        activation_mode: str = DEFAULT_ACTIVATION_MODE,
    ) -> None:
        if activation_mode not in {"click_input", "invoke"}:
            raise ValueError(
                f"Unsupported activation_mode: {activation_mode!r} "
                "(expected 'click_input' or 'invoke')."
            )
        self.window_title = window_title
        self.activation_mode = activation_mode
        self._desktop = Desktop(backend="uia")

    def focus(self) -> None:
        win = self.find_window()
        core = _find_core_window_child(win)
        _restore_and_focus_window(win, core)

    def _activate(
        self,
        ctrl: Any,
        label: str,
        *,
        mode: str | None = None,
    ) -> str:
        chosen_mode = self.activation_mode if mode is None else mode
        if chosen_mode not in {"click_input", "invoke"}:
            raise ValueError(
                f"Unsupported activation mode: {chosen_mode!r} "
                "(expected 'click_input' or 'invoke')."
            )
        if chosen_mode == "click_input":
            self.focus()
            time.sleep(0.1)
        return _activate_control(ctrl, label, mode=chosen_mode)
        win = self.find_window()
        core = _find_core_window_child(win)
        _restore_and_focus_window(win, core)
        win = self.find_window()
        try:
            win.set_focus()
        except Exception:
            pass

    def find_window(self) -> Any:
        target_title = self.window_title.strip().lower()
        for win in self._desktop.windows(visible_only=True):
            if _safe_class(win) != WINDOW_CLASS_NAME:
                continue
            try:
                title = (win.window_text() or "").strip().lower()
            except Exception:
                continue
            if title != target_title:
                continue
            if _find_core_window_child(win) is not None:
                return win
        raise SolitaireUIError(
            f"Window {self.window_title!r} (class={WINDOW_CLASS_NAME}) not found."
        )

    def core_window(self) -> Any:
        win = self.find_window()
        core = _find_core_window_child(win)
        if core is None:
            raise SolitaireUIError(
                f"{CORE_WINDOW_CLASS_NAME} child not found inside {self.window_title!r}."
            )
        return core

    def wait_until(
        self,
        condition: Callable[[], Any],
        *,
        timeout: float = 15.0,
        poll_interval: float = 0.25,
        description: str = "UI condition",
    ) -> Any:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = condition()
            if result:
                return result
            time.sleep(poll_interval)
        raise SolitaireUIError(f"Timed out after {timeout:.1f}s waiting for {description}.")

    def detect_screen(self) -> ScreenState:
        core = self.core_window()

        # Priority order handles overlays sitting above active underlying screens.
        if _find_reward_unlocked_controls(core) is not None:
            return ScreenState.REWARD_UNLOCKED

        if _find_by_auto_id(core, "anim_wrapper_1", max_depth=2) is not None:
            return ScreenState.LEVEL_UP

        title_node = _find_by_auto_id(core, "title_text", max_depth=2)
        if title_node is not None and "challenge complete" in clean_ui_text(_safe_name(title_node)).lower():
            return ScreenState.WIN_SCREEN

        if _find_by_auto_id(core, "popup_0", max_depth=2) is not None:
            return ScreenState.CHALLENGE_OBJECTIVE

        selector = _find_by_auto_id(core, "content_layout_selector_0", max_depth=2)
        if selector is not None:
            if _is_event_award_panel(selector):
                return ScreenState.EVENT_AWARD
            return ScreenState.EVENT_CHALLENGE_LIST

        dc_tabs = _find_by_auto_id(core, "DC_tabs_2", max_depth=2)
        if dc_tabs is not None:
            if _find_by_auto_id(dc_tabs, "button_today", max_depth=3) is not None:
                return ScreenState.DAILY_CALENDAR
            if (
                _find_first(
                    dc_tabs,
                    lambda n: bool(_DAILY_BUTTON_ID_RE.match(_safe_auto_id(n))),
                    max_depth=4,
                )
                is not None
            ):
                return ScreenState.DAILY_DAY
            return ScreenState.DAILY_CALENDAR

        if _find_by_auto_id(core, "button_show_challenges_7", max_depth=2) is not None:
            return ScreenState.EVENTS_HUB

        if _is_end_game_confirm_visible(core):
            return ScreenState.END_GAME_CONFIRM

        if _find_by_auto_id(core, "titleBarContent", max_depth=2) is not None and (
            _find_by_auto_id(core, "content_buttons", max_depth=2) is not None
            or _find_by_auto_id(core, "Group_Tableau", max_depth=2) is not None
            or _find_by_auto_id(core, "Group_Stock", max_depth=2) is not None
        ):
            return ScreenState.IN_GAME

        return ScreenState.UNKNOWN
    
    # --- Daily Challenges Hub & Calendar ---

    def open_calendar_tab(self, *, timeout: float = 10.0) -> None:
        core = self.core_window()
        tab = _find_by_auto_id(core, "tab_2_4", max_depth=4)
        if tab is None:
            raise SolitaireUIError("Calendar tab (tab_2_4) not found.")
        self._activate(tab, "Calendar tab")
        self.wait_until(
            lambda: self.detect_screen() == ScreenState.DAILY_CALENDAR,
            timeout=timeout,
            description="Daily Challenges Calendar view",
        )
        
    def read_calendar_month_year(self) -> tuple[int, int]:
        core = self.core_window()
        date_node = _find_by_auto_id(core, "date", max_depth=5)
        if date_node is None:
            raise SolitaireUIError("Calendar header (AutoId='date') not found.")
        return _parse_calendar_month_year(_safe_name(date_node))

    def read_calendar_days(self, *, today: date | None = None) -> list[CalendarDay]:
        reference_today = date.today() if today is None else today
        core = self.core_window()
        content = _find_by_auto_id(core, "content_tab_content_3", max_depth=4)
        if content is None:
            raise SolitaireUIError("Calendar content panel (content_tab_content_3) not found.")
        year, month = self.read_calendar_month_year()

        days: list[CalendarDay] = []
        for node in _find_all(
            content,
            lambda n: bool(_CELL_ID_RE.match(_safe_auto_id(n))),
            max_depth=3,
        ):
            parsed = _build_calendar_day(node, year, month, reference_today)
            if parsed is not None:
                days.append(parsed)
        days.sort(key=lambda item: item.day)
        return days

    def navigate_calendar_month(self, direction: str, *, timeout: float = 10.0) -> tuple[int, int]:
        if direction not in {"prev", "next"}:
            raise ValueError("direction must be 'prev' or 'next'.")
        auto_id = "button_left_1" if direction == "prev" else "button_right_1"
        before = self.read_calendar_month_year()
        btn = _find_by_auto_id(self.core_window(), auto_id, max_depth=5)
        if btn is None:
            raise SolitaireUIError(f"Calendar navigation button ({auto_id}) not found.")
        self._activate(btn, auto_id)

        def _month_changed() -> tuple[int, int] | None:
            current = self.read_calendar_month_year()
            return current if current != before else None

        return self.wait_until(
            _month_changed,
            timeout=timeout,
            description=f"calendar month change ({direction})",
        )

    def select_calendar_day(
        self,
        day_num: int,
        *,
        timeout: float = 10.0,
        retry_interval: float = 2.5,
        max_attempts: int = 3,
    ) -> None:
        self.focus()
        time.sleep(0.2)
        days = self.read_calendar_days()
        target = next((item for item in days if item.day == day_num), None)
        if target is None:
            raise SolitaireUIError(f"Calendar day {day_num} not found in current month view.")

        deadline = time.monotonic() + timeout
        last_state = ScreenState.UNKNOWN
        last_error = ""
        methods_tried: list[str] = []

        for attempt in range(1, max_attempts + 1):
            last_state = self.detect_screen()
            if last_state == ScreenState.DAILY_DAY:
                return

            if attempt == 1:
                btn = target.element
            else:
                self.focus()
                time.sleep(0.15)
                btn = _find_calendar_day_element(self.core_window(), target.auto_id)
                if btn is None:
                    last_state = self.detect_screen()
                    if last_state == ScreenState.DAILY_DAY:
                        return
                    last_error = f"Calendar cell {target.auto_id} not found on retry {attempt}"
                    time.sleep(0.25)
                    continue

            if self.activation_mode == "click_input":
                chosen_mode = "click_input"
            else:
                use_fallback_click = attempt == max_attempts and max_attempts > 1
                chosen_mode = "click_input" if use_fallback_click else "invoke"
            methods_tried.append(chosen_mode)
            attempt_failed = False
            try:
                self._activate(btn, target.auto_id, mode=chosen_mode)
            except SolitaireUIError as exc:
                attempt_failed = True
                last_error = str(exc)

            if attempt == max_attempts:
                attempt_deadline = deadline
            else:
                wait_slice = 0.5 if attempt_failed else retry_interval
                attempt_deadline = min(deadline, time.monotonic() + wait_slice)

            while time.monotonic() < attempt_deadline:
                last_state = self.detect_screen()
                if last_state == ScreenState.DAILY_DAY:
                    return
                time.sleep(0.25)

            if time.monotonic() >= deadline:
                break

        last_state = self.detect_screen()
        if last_state == ScreenState.DAILY_DAY:
            return

        error_note = f", last_error={last_error!r}" if last_error else ""
        raise SolitaireUIError(
            f"Timed out after {timeout:.1f}s waiting for Daily Challenges view for day {day_num} "
            f"(auto_id={target.auto_id}, last_screen={last_state.value}, "
            f"methods={methods_tried}{error_note})."
        )
    
    def read_daily_challenges(self) -> list[ChallengeTile]:
        core = self.core_window()
        content = _find_by_auto_id(core, "content_tab_content_3", max_depth=4)
        if content is None:
            raise SolitaireUIError("Daily challenge panel (content_tab_content_3) not found.")

        tiles: list[ChallengeTile] = []
        for node in _find_all(
            content,
            lambda n: bool(_DAILY_BUTTON_ID_RE.match(_safe_auto_id(n))),
            max_depth=3,
        ):
            auto_id = _safe_auto_id(node)
            match = _DAILY_BUTTON_ID_RE.match(auto_id)
            assert match is not None
            index = int(match.group(1))
            raw_name = _safe_name(node)
            game_mode, challenge_type, difficulty, is_completed = _parse_challenge_tile_name(
                raw_name
            )
            tiles.append(
                ChallengeTile(
                    index=index,
                    auto_id=auto_id,
                    raw_name=raw_name,
                    game_mode=game_mode,
                    challenge_type=challenge_type,
                    difficulty=difficulty,
                    is_completed=is_completed,
                    label_number=index,
                    element=node,
                )
            )
        tiles.sort(key=lambda item: item.index)
        return tiles

    def open_daily_challenge(self, index: int, *, timeout: float = 10.0) -> ChallengeObjectiveInfo:
        tiles = self.read_daily_challenges()
        target = next((item for item in tiles if item.index == index), None)
        if target is None:
            raise SolitaireUIError(f"Daily challenge tile #{index} not found.")
        self._activate(target.element, target.auto_id)
        self.wait_until(
            lambda: self.detect_screen() == ScreenState.CHALLENGE_OBJECTIVE,
            timeout=timeout,
            description=f"Challenge Objective popup for tile #{index}",
        )
        return self.read_challenge_objective()
    
    # --- Challenge Objective Popup & Active Game ---

    def read_challenge_objective(self) -> ChallengeObjectiveInfo:
        popup = _find_by_auto_id(self.core_window(), "popup_0", max_depth=3)
        if popup is None:
            raise SolitaireUIError("Challenge Objective popup (popup_0) not found.")

        game_node = _find_by_auto_id(popup, "text_game_mode", max_depth=3)
        goal_node = _find_by_auto_id(popup, "text_goal", max_depth=3)
        if goal_node is None:
            raise SolitaireUIError("Challenge goal text (text_goal) not found in popup_0.")

        game_mode = clean_ui_text(_safe_name(game_node)) if game_node is not None else ""
        goal_text = clean_ui_text(_safe_name(goal_node))

        texts = [
            clean_ui_text(_safe_name(node))
            for node in _find_all_by_auto_id(popup, "text", max_depth=3)
        ]
        difficulty: str | None = None
        rewards: list[str] = []
        for idx, value in enumerate(texts):
            if value.lower().startswith("difficulty") and idx + 1 < len(texts):
                difficulty = texts[idx + 1]
            elif value.lower().startswith("reward"):
                rewards.extend(item for item in texts[idx + 1 :] if item)
                break

        return ChallengeObjectiveInfo(
            game_mode=game_mode,
            goal_text=goal_text,
            difficulty=difficulty,
            rewards=tuple(rewards),
        )

    def click_objective_play(self, *, timeout: float = 15.0) -> None:
        popup = _find_by_auto_id(self.core_window(), "popup_0", max_depth=3)
        if popup is None:
            raise SolitaireUIError("Challenge Objective popup (popup_0) not found.")
        play_btn = _find_by_auto_id(popup, "button_1", max_depth=3)
        if play_btn is None:
            raise SolitaireUIError("Play button (button_1) not found in popup_0.")
        self._activate(play_btn, "Play (popup_0)")
        self.wait_for_board_dealt(timeout=timeout)

    def _wait_for_settled_screen(
        self,
        *,
        excluded_states: frozenset[ScreenState],
        timeout: float,
        description: str,
    ) -> ScreenState:
        last_state = ScreenState.UNKNOWN

        def _check() -> ScreenState | None:
            nonlocal last_state
            last_state = self.detect_screen()
            return None if last_state in excluded_states else last_state

        try:
            return self.wait_until(_check, timeout=timeout, description=description)
        except SolitaireUIError as exc:
            raise SolitaireUIError(f"{exc} (last screen={last_state.value})") from exc

    def click_objective_cancel(self, *, timeout: float = 10.0) -> ScreenState:
        popup = _find_by_auto_id(self.core_window(), "popup_0", max_depth=3)
        if popup is None:
            raise SolitaireUIError("Challenge Objective popup (popup_0) not found.")
        cancel_btn = _find_by_auto_id(popup, "button_2", max_depth=3)
        if cancel_btn is None:
            raise SolitaireUIError("Cancel button (button_2) not found in popup_0.")
        self._activate(cancel_btn, "Cancel (popup_0)")
        return self._wait_for_settled_screen(
            excluded_states=frozenset({ScreenState.CHALLENGE_OBJECTIVE, ScreenState.UNKNOWN}),
            timeout=timeout,
            description="Challenge Objective popup to close and underlying screen to settle",
        )
    
    def wait_for_board_dealt(self, *, timeout: float = 15.0) -> None:
        def _ready() -> bool:
            if self.detect_screen() != ScreenState.IN_GAME:
                return False
            core = self.core_window()
            return (
                _find_by_auto_id(core, "content_buttons", max_depth=2) is not None
                and _has_dealt_cards(core)
            )

        self.wait_until(_ready, timeout=timeout, description="dealt puzzle board")

    def read_game_hud(self) -> GameHudInfo:
        bar = _find_by_auto_id(self.core_window(), "titleBarContent", max_depth=3)
        if bar is None:
            raise SolitaireUIError("In-game title bar (titleBarContent) not found.")

        def _text_of(auto_id: str) -> str:
            node = _find_by_auto_id(bar, auto_id, max_depth=3)
            return clean_ui_text(_safe_name(node)) if node is not None else ""

        score_text = _text_of("txt_score")
        parsed_score = parse_score_progress(score_text)
        current, target = parsed_score if parsed_score is not None else (None, None)
        # Spider Score Challenges expose 'Score' via txt_short rather than txt_long.
        objective_label = _text_of("txt_long") or _text_of("txt_short")

        return GameHudInfo(
            objective_label=objective_label,
            score_text=score_text,
            difficulty=_text_of("txt_game_difficulty"),
            xp_text=_text_of("txt_xp_amount_1"),
            score_current=current,
            score_target=target,
        )

    def exit_current_game(
        self,
        *,
        timeout: float,
        retry_interval: float,
        max_attempts: int,
    ) -> ScreenState:
        """Exit an active puzzle via Back -> End Game and wait until back on the hub."""
        self.focus()
        deadline = time.monotonic() + timeout
        back_attempts = 0
        confirm_attempts = 0
        last_back_at = 0.0
        last_confirm_at = 0.0
        last_state = ScreenState.UNKNOWN
        last_error = ""
        exit_targets = frozenset(
            {
                ScreenState.DAILY_DAY,
                ScreenState.DAILY_CALENDAR,
                ScreenState.EVENTS_HUB,
                ScreenState.EVENT_CHALLENGE_LIST,
                ScreenState.EVENT_AWARD,
                ScreenState.WIN_SCREEN,
                ScreenState.LEVEL_UP,
                ScreenState.REWARD_UNLOCKED,
            }
        )

        while time.monotonic() < deadline:
            last_state = self.detect_screen()
            if last_state in exit_targets:
                return last_state

            now = time.monotonic()
            if last_state == ScreenState.END_GAME_CONFIRM:
                if confirm_attempts < max_attempts and (
                    confirm_attempts == 0 or now - last_confirm_at >= retry_interval
                ):
                    if confirm_attempts > 0 and self.activation_mode != "click_input":
                        self.focus()
                    confirm_btn = _find_end_game_confirm_button(self.core_window())
                    if confirm_btn is not None and _safe_enabled(confirm_btn):
                        try:
                            self._activate(confirm_btn, "End Game (confirm dialog)")
                        except SolitaireUIError as exc:
                            last_error = str(exc)
                        confirm_attempts += 1
                        last_confirm_at = time.monotonic()
                time.sleep(0.25)
                continue

            if last_state == ScreenState.IN_GAME:
                if back_attempts < max_attempts and (
                    back_attempts == 0 or now - last_back_at >= retry_interval
                ):
                    if back_attempts > 0 and self.activation_mode != "click_input":
                        self.focus()
                    back_btn = _find_in_game_back_button(self.core_window())
                    if back_btn is not None and _safe_enabled(back_btn):
                        try:
                            self._activate(back_btn, "Back (in-game title bar)")
                        except SolitaireUIError as exc:
                            last_error = str(exc)
                        back_attempts += 1
                        last_back_at = time.monotonic()
                time.sleep(0.25)
                continue

            time.sleep(0.25)

        error_note = f", last_error={last_error!r}" if last_error else ""
        raise SolitaireUIError(
            f"Timed out after {timeout:.1f}s exiting puzzle back to hub "
            f"(last screen={last_state.value}, back_attempts={back_attempts}, "
            f"confirm_attempts={confirm_attempts}{error_note})."
        )
    
    # --- Events Hub & Challenge Picker ---

    def read_event_hub(self) -> EventHubInfo:
        core = self.core_window()
        title_node = _find_by_auto_id(core, "text_event_title", max_depth=3)
        timer_node = _find_by_auto_id(core, "timer_text", max_depth=3)
        comp_node = _find_by_auto_id(core, "challenge_complete_text", max_depth=3)

        completed: int | None = None
        total: int | None = None
        if comp_node is not None:
            match = _EVENT_COMPLETE_RE.search(clean_ui_text(_safe_name(comp_node)))
            if match:
                completed, total = int(match.group(1)), int(match.group(2))

        current_num: int | None = None
        for node in _find_all_by_auto_id(core, "challenge_title_text", max_depth=3):
            match = _EVENT_CHALLENGE_NUM_RE.match(clean_ui_text(_safe_name(node)))
            if match:
                current_num = int(match.group(1))
                break

        return EventHubInfo(
            title=clean_ui_text(_safe_name(title_node)) if title_node is not None else "",
            timer_text=clean_ui_text(_safe_name(timer_node)) if timer_node is not None else "",
            completed=completed,
            total=total,
            current_challenge_num=current_num,
        )

    def _find_event_award_panel(self) -> Any | None:
        panel = _find_by_auto_id(self.core_window(), "content_layout_selector_0", max_depth=2)
        if panel is not None and _is_event_award_panel(panel):
            return panel
        return None

    def dismiss_event_award(self, *, timeout: float = 10.0) -> ScreenState:
        """Click OK on an active Event Award popup and wait until it clears or advances."""
        if self._find_event_award_panel() is None:
            return self.detect_screen()

        def _ready_to_click() -> tuple[str, Any, tuple[tuple[int, ...] | None, str] | None] | None:
            panel = self._find_event_award_panel()
            if panel is None:
                return ("gone", None, None)
            ok_btn = _find_by_auto_id(panel, "button_ok", max_depth=3)
            if ok_btn is None or not _safe_enabled(ok_btn):
                return None
            return ("ready", ok_btn, _event_award_signature(panel))

        status, ok_btn, prev_sig = self.wait_until(
            _ready_to_click,
            timeout=timeout,
            description="enabled OK button on Event Award popup",
        )
        if status == "gone":
            return self.detect_screen()

        assert prev_sig is not None
        self._activate(ok_btn, "OK (Event Award)")

        def _cleared_or_replaced() -> bool:
            panel = self._find_event_award_panel()
            if panel is None:
                return True
            return not _is_same_event_award(_event_award_signature(panel), prev_sig)

        self.wait_until(
            _cleared_or_replaced,
            timeout=timeout,
            description="Event Award popup to close or advance",
        )
        return self.detect_screen()
    
    def open_event_challenge_list(
        self,
        *,
        timeout: float = 10.0,
        max_awards: int = 10,
    ) -> None:
        deadline = time.monotonic() + timeout
        invoked = False
        last_state = ScreenState.UNKNOWN
        dismissed_awards = 0

        while time.monotonic() < deadline:
            last_state = self.detect_screen()
            if last_state == ScreenState.EVENT_CHALLENGE_LIST:
                return
            if last_state == ScreenState.EVENT_AWARD:
                dismissed_awards += 1
                if dismissed_awards > max_awards:
                    raise SolitaireUIError(
                        f"Dismissed more than {max_awards} Event Award popups while "
                        "opening the challenge list."
                    )
                self.dismiss_event_award(timeout=timeout)
                invoked = False
                deadline = time.monotonic() + timeout
                continue
            if last_state == ScreenState.EVENTS_HUB and not invoked:
                btn = _find_by_auto_id(self.core_window(), "button_show_challenges_7", max_depth=3)
                if btn is None or not _safe_enabled(btn):
                    time.sleep(0.25)
                    continue
                self._activate(btn, "Challenges (Events hub)")
                invoked = True
            time.sleep(0.25)

        raise SolitaireUIError(
            f"Timed out after {timeout:.1f}s waiting for Event 'Choose a challenge' modal "
            f"(last screen={last_state.value})."
        )
    
    def read_event_challenges(self) -> list[ChallengeTile]:
        modal = _find_by_auto_id(self.core_window(), "content_layout_selector_0", max_depth=3)
        if modal is None:
            raise SolitaireUIError("Event challenge modal (content_layout_selector_0) not found.")

        tiles: list[ChallengeTile] = []
        for node in _find_all(
            modal,
            lambda n: bool(_EVENT_TILE_ID_RE.match(_safe_auto_id(n))),
            max_depth=4,
        ):
            auto_id = _safe_auto_id(node)
            match = _EVENT_TILE_ID_RE.match(auto_id)
            assert match is not None
            index = int(match.group(1))
            raw_name = _safe_name(node)
            game_mode, challenge_type, difficulty, is_completed = _parse_challenge_tile_name(
                raw_name
            )
            num_node = _find_by_auto_id(node, "txt", max_depth=2)
            num_raw = clean_ui_text(_safe_name(num_node)) if num_node is not None else ""
            label_number = int(num_raw) if num_raw.isdigit() else index + 1
            tiles.append(
                ChallengeTile(
                    index=index,
                    auto_id=auto_id,
                    raw_name=raw_name,
                    game_mode=game_mode,
                    challenge_type=challenge_type,
                    difficulty=difficulty,
                    is_completed=is_completed,
                    label_number=label_number,
                    element=node,
                )
            )
        tiles.sort(key=lambda item: item.label_number or item.index)
        return tiles

    def select_event_challenge(self, challenge_number: int, *, timeout: float = 10.0) -> ScreenState:
        tiles = self.read_event_challenges()
        target = next((item for item in tiles if item.label_number == challenge_number), None)
        if target is None:
            raise SolitaireUIError(f"Event challenge #{challenge_number} not found.")
        self._activate(target.element, target.auto_id)
        return self.wait_until(
            lambda: (
                state
                if (state := self.detect_screen()) != ScreenState.EVENT_CHALLENGE_LIST
                else None
            ),
            timeout=timeout,
            description=f"transition after selecting Event challenge #{challenge_number}",
        )
    
    def close_event_challenge_list(self, *, timeout: float = 10.0) -> None:
        modal = _find_by_auto_id(self.core_window(), "content_layout_selector_0", max_depth=3)
        if modal is None:
            return
        close_btn = _find_by_auto_id(modal, "button_close_2", max_depth=3)
        if close_btn is None:
            raise SolitaireUIError("Close button (button_close_2) not found in event modal.")
        self._activate(close_btn, "Close (event modal)")
        self.wait_until(
            lambda: self.detect_screen() != ScreenState.EVENT_CHALLENGE_LIST,
            timeout=timeout,
            description="Event modal to close",
        )

    def click_event_play(
        self,
        *,
        timeout: float = 15.0,
        poll_interval: float = 0.25,
    ) -> ScreenState:
        play_btn = _find_by_auto_id(self.core_window(), "button_play_0", max_depth=3)
        if play_btn is None:
            raise SolitaireUIError("Event PLAY! button (button_play_0) not found.")
        self._activate(play_btn, "PLAY! (Events hub)")

        last_state = ScreenState.UNKNOWN
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            last_state = self.detect_screen()
            if last_state == ScreenState.CHALLENGE_OBJECTIVE:
                return last_state
            time.sleep(poll_interval)

        if last_state == ScreenState.IN_GAME:
            return last_state
        raise SolitaireUIError(
            f"Timed out after {timeout:.1f}s waiting for Challenge Objective popup "
            f"after Event PLAY! (last screen={last_state.value})."
        )
    
    # --- Completion & Level-Up Overlays ---

    def read_win_screen(self) -> WinScreenInfo:
        core = self.core_window()
        title_node = _find_by_auto_id(core, "title_text", max_depth=2)
        goal_node = _find_by_auto_id(core, "goal_text", max_depth=2)
        level_node = _find_by_auto_id(core, "level_number", max_depth=2)
        continue_btn = _find_by_auto_id(core, "button_continue", max_depth=2)
        skip_node = _find_by_auto_id(core, "text_skip", max_depth=2)

        stats: dict[str, str] = {}
        pending_title: str | None = None
        try:
            top_children = core.children()
        except Exception:
            top_children = []
        for child in top_children:
            aid = _safe_auto_id(child)
            if aid == "stat_title":
                pending_title = clean_ui_text(_safe_name(child))
            elif aid == "stat_value" and pending_title:
                stats[pending_title] = clean_ui_text(_safe_name(child))
                pending_title = None

        level_raw = clean_ui_text(_safe_name(level_node)) if level_node is not None else ""
        return WinScreenInfo(
            title=clean_ui_text(_safe_name(title_node)) if title_node is not None else "",
            goal_text=clean_ui_text(_safe_name(goal_node)) if goal_node is not None else "",
            level_number=int(level_raw) if level_raw.isdigit() else None,
            stats=stats,
            has_continue_button=continue_btn is not None and _safe_enabled(continue_btn),
            has_skip_prompt=skip_node is not None,
        )

    def dismiss_level_up(self, *, timeout: float) -> None:
        modal = _find_by_auto_id(self.core_window(), "anim_wrapper_1", max_depth=2)
        if modal is None:
            return
        ok_btn = _find_by_auto_id(modal, "button_ok", max_depth=3)
        if ok_btn is None:
            raise SolitaireUIError("OK button (button_ok) not found inside LEVEL-UP! modal.")
        self._activate(ok_btn, "OK (LEVEL-UP!)")
        self.wait_until(
            lambda: _find_by_auto_id(self.core_window(), "anim_wrapper_1", max_depth=2) is None,
            timeout=timeout,
            description="LEVEL-UP! modal to close",
        )

    def dismiss_reward_unlocked(self, *, timeout: float) -> None:
        """Click 'No Thanks' (or safe dismiss button) on the 'Reward Unlocked!' modal."""
        if _find_reward_unlocked_controls(self.core_window()) is None:
            return

        def _ready_to_click() -> tuple[str, Any, str, tuple[str, str, str] | None] | None:
            controls = _find_reward_unlocked_controls(self.core_window())
            if controls is None:
                return ("gone", None, "", None)
            btn, btn_label = _find_reward_dismiss_button(controls)
            if btn is None or not _safe_enabled(btn):
                return None
            return ("ready", btn, btn_label, _reward_unlocked_signature(controls))

        status, dismiss_btn, btn_label, prev_sig = self.wait_until(
            _ready_to_click,
            timeout=timeout,
            description="enabled dismiss button on Reward Unlocked! modal",
        )
        if status == "gone":
            return

        assert prev_sig is not None
        self._activate(dismiss_btn, f"{btn_label} (Reward Unlocked!)")

        def _cleared_or_replaced() -> bool:
            controls = _find_reward_unlocked_controls(self.core_window())
            if controls is None:
                return True
            return _reward_unlocked_signature(controls) != prev_sig

        self.wait_until(
            _cleared_or_replaced,
            timeout=timeout,
            description="Reward Unlocked! modal to close or advance",
        )

    def dismiss_win_and_level_up(
        self,
        *,
        timeout: float,
        level_up_timeout: float,
        win_close_timeout: float,
    ) -> WinScreenInfo:
        """Handle optional LEVEL-UP! and Reward Unlocked! modals, click Continue, and confirm hub return."""
        deadline = time.monotonic() + timeout
        captured: WinScreenInfo | None = None
        continue_clicked = False
        hub_streak = 0
        level_ups = 0
        rewards = 0
        last_state: ScreenState | None = None
        last_has_continue: bool | None = None
        seen_states: list[str] = []

        while time.monotonic() < deadline:
            state = self.detect_screen()
            last_state = state
            _record_state_transition(seen_states, state)

            if state == ScreenState.REWARD_UNLOCKED:
                hub_streak = 0
                rewards += 1
                remaining = max(1.0, deadline - time.monotonic())
                self.dismiss_reward_unlocked(timeout=min(level_up_timeout, remaining))
                continue

            if state == ScreenState.LEVEL_UP:
                hub_streak = 0
                level_ups += 1
                remaining = max(1.0, deadline - time.monotonic())
                self.dismiss_level_up(timeout=min(level_up_timeout, remaining))
                continue

            if state == ScreenState.WIN_SCREEN:
                hub_streak = 0
                info = self.read_win_screen()
                captured = info
                last_has_continue = info.has_continue_button
                if info.has_continue_button:
                    btn = _find_by_auto_id(self.core_window(), "button_continue", max_depth=2)
                    if btn is not None:
                        self._activate(btn, "Continue (Win Screen)")
                        continue_clicked = True
                        remaining = max(1.0, deadline - time.monotonic())
                        next_state = self.wait_until(
                            lambda: (
                                cur
                                if (cur := self.detect_screen()) != ScreenState.WIN_SCREEN
                                else None
                            ),
                            timeout=min(win_close_timeout, remaining),
                            description="return from Win Screen",
                        )
                        last_state = next_state
                        _record_state_transition(seen_states, next_state)
                        if next_state in _POST_WIN_HUB_STATES:
                            hub_streak = 1
                            time.sleep(0.3)
                        continue
            elif state in _POST_WIN_HUB_STATES:
                hub_streak += 1
                required_polls = 2 if continue_clicked else 3
                if hub_streak >= required_polls:
                    return captured or _empty_win_screen_info()
            else:
                hub_streak = 0

            time.sleep(0.3)

        last_label = last_state.value if last_state is not None else "None"
        raise SolitaireUIError(
            f"Timed out after {timeout:.1f}s waiting to dismiss win/level-up/reward screen "
            f"(last_state={last_label}, seen={seen_states}, continue_clicked={continue_clicked}, "
            f"has_continue={last_has_continue}, level_ups={level_ups}, rewards={rewards})."
        )
    
def main() -> None:
    ui = SolitaireUI()
    ui.focus()
    screen = ui.detect_screen()
    print(f"Detected screen: {screen.value}")

    if screen == ScreenState.DAILY_CALENDAR:
        year, month = ui.read_calendar_month_year()
        days = ui.read_calendar_days()
        incomplete = [d for d in days if not d.is_future and not d.is_completed]
        print(f"Calendar: {month}/{year} | {len(days)} cells | {len(incomplete)} incomplete")
        print(f"Sample incomplete days: {[f'{d.day}({d.completed}/{d.total})' for d in incomplete[:10]]}")
    elif screen == ScreenState.DAILY_DAY:
        for tile in ui.read_daily_challenges():
            print(f"  #{tile.index}: {tile.game_mode} | {tile.challenge_type} | {tile.difficulty} | completed={tile.is_completed}")
    elif screen == ScreenState.CHALLENGE_OBJECTIVE:
        print(ui.read_challenge_objective())
    elif screen == ScreenState.IN_GAME:
        print(ui.read_game_hud())
    elif screen == ScreenState.EVENTS_HUB:
        print(ui.read_event_hub())
    elif screen == ScreenState.EVENT_CHALLENGE_LIST:
        tiles = ui.read_event_challenges()
        incomplete = [t.label_number for t in tiles if not t.is_completed]
        print(f"Event modal: {len(tiles)} challenges | incomplete={incomplete}")
    elif screen == ScreenState.EVENT_AWARD:
        print("Event Award popup detected (content_layout_selector_0 + button_ok)")
    elif screen == ScreenState.REWARD_UNLOCKED:
        controls = _find_reward_unlocked_controls(ui.core_window())
        sig = _reward_unlocked_signature(controls) if controls is not None else None
        print(f"Reward Unlocked popup detected: {sig}")
    elif screen == ScreenState.WIN_SCREEN:
        print(ui.read_win_screen())


if __name__ == "__main__":
    main()
    