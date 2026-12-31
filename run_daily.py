from __future__ import annotations

import argparse
import calendar
import sys
import time
from datetime import date
from pathlib import Path

from msft_ui import ScreenState, SolitaireUI, SolitaireUIError
from runner_common import (
    DEFAULT_CONFIG_PATH,
    PuzzleOutcome,
    RunLogger,
    RunnerConfig,
    execute_open_popup_challenge,
    open_solvitaire_client,
    parse_csv_set,
    should_skip_tile,
    should_stop_after_outcome,
    write_run_summary,
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automate Microsoft Solitaire Daily Challenges from the Calendar or Day view."
    )
    parser.add_argument("--day", type=int, help="Run only this day number in the visible month.")
    parser.add_argument(
        "--start-day",
        type=int,
        help="Starting day of the month (switches to Calendar if started on a Day tab).",
    )
    parser.add_argument(
        "--end-day",
        type=int,
        help=(
            "Ending day of the month (defaults to the month's final day, "
            "or today if in the current month)."
        ),
    )
    parser.add_argument(
        "--newest-first",
        action="store_true",
        help="Process incomplete Calendar days from newest to oldest.",
    )
    parser.add_argument("--max-days", type=int, help="Stop after processing this many days.")
    parser.add_argument(
        "--max-challenges",
        type=int,
        help="Stop after processing this many attempted challenges.",
    )
    parser.add_argument(
        "--modes",
        help="Comma-separated allowed game modes (e.g. klondike,spider).",
    )
    parser.add_argument(
        "--skip-types",
        help="Comma-separated challenge type substrings to skip (e.g. score,stack).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Open popups, log parsed Solvitaire commands, and click Cancel without playing.",
    )
    parser.add_argument(
        "--stop-on-fail",
        action="store_true",
        help="Stop and leave the board/Solvitaire open when a puzzle fails instead of continuing.",
    )
    parser.add_argument(
        "--include-completed",
        action="store_true",
        help="Ignore completion state and include already-completed days and challenges.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to config.json containing solvitaire_exe_path (default: {DEFAULT_CONFIG_PATH}).",
    )
    parser.add_argument(
        "--exe-path",
        help="Optional override path to solvitairec.exe (overrides config.json).",
    )
    parser.add_argument(
        "--win-timeout",
        type=float,
        default=None,
        help="Optional override for win_wait_timeout in config.json.",
    )
    parser.add_argument(
        "--dismiss-timeout",
        type=float,
        default=None,
        help="Optional override for win_dismiss_timeout in config.json.",
    )
    parser.add_argument(
        "--exit-timeout",
        type=float,
        default=None,
        help="Optional override for exit_game_timeout in config.json.",
    )
    return parser.parse_args()


def _build_config(args: argparse.Namespace) -> RunnerConfig:
    excluded = parse_csv_set(args.skip_types) or frozenset()
    return RunnerConfig(
        dry_run=args.dry_run,
        config_path=args.config,
        exe_path=args.exe_path,
        win_wait_timeout=args.win_timeout,
        win_dismiss_timeout=args.dismiss_timeout,
        exit_game_timeout=args.exit_timeout,
        stop_on_fail=args.stop_on_fail,
        include_completed=args.include_completed,
        allowed_modes=parse_csv_set(args.modes),
        excluded_types=excluded,
        apply_daily_filters=True,
    )


def _count_attempted_outcomes(outcomes: list[PuzzleOutcome]) -> int:
    return sum(1 for item in outcomes if item.status != "SKIPPED")


def _validate_day_args(args: argparse.Namespace) -> None:
    if args.day is not None and (args.start_day is not None or args.end_day is not None):
        raise ValueError("Cannot combine --day with --start-day or --end-day.")
    for flag, value in (
        ("--day", args.day),
        ("--start-day", args.start_day),
        ("--end-day", args.end_day),
    ):
        if value is not None and value < 1:
            raise ValueError(f"{flag} must be >= 1, got {value}.")
    if (
        args.start_day is not None
        and args.end_day is not None
        and args.start_day > args.end_day
    ):
        raise ValueError(
            f"--start-day ({args.start_day}) cannot be greater than --end-day ({args.end_day})."
        )


def _uses_calendar_args(args: argparse.Namespace) -> bool:
    return any(
        (
            args.day is not None,
            args.start_day is not None,
            args.end_day is not None,
            args.newest_first,
            args.max_days is not None,
        )
    )


def _resolve_day_range(
    year: int,
    month: int,
    args: argparse.Namespace,
    *,
    today: date | None = None,
) -> tuple[int, int, int, int]:
    """Return (start_day, requested_end_day, effective_end_day, last_day_of_month)."""
    reference_today = date.today() if today is None else today
    last_day = calendar.monthrange(year, month)[1]

    if (year, month) < (reference_today.year, reference_today.month):
        max_available_day = last_day
    elif (year, month) == (reference_today.year, reference_today.month):
        max_available_day = min(last_day, reference_today.day)
    else:
        max_available_day = 0

    if args.day is not None:
        if args.day > last_day:
            raise ValueError(
                f"--day {args.day} is out of range for {month:02d}/{year} (1..{last_day})."
            )
        return args.day, args.day, min(args.day, max_available_day), last_day

    if args.start_day is not None and args.start_day > last_day:
        raise ValueError(
            f"--start-day {args.start_day} is out of range for {month:02d}/{year} (1..{last_day})."
        )
    if args.end_day is not None and args.end_day > last_day:
        raise ValueError(
            f"--end-day {args.end_day} is out of range for {month:02d}/{year} (1..{last_day})."
        )

    start_day = 1 if args.start_day is None else args.start_day
    requested_end = max_available_day if args.end_day is None else args.end_day
    effective_end = min(requested_end, max_available_day)
    return start_day, requested_end, effective_end, last_day


def _format_challenge_label(day_label: str, tile_index: int) -> str:
    """Format a Daily Challenge log label so '#' attaches to Challenge, not Day."""
    return f"{day_label} - Challenge #{tile_index}"


def _select_target_days(
    ui: SolitaireUI,
    args: argparse.Namespace,
    logger: RunLogger,
) -> tuple[int, int, list[int]]:
    year, month = ui.read_calendar_month_year()
    today = date.today()
    start_day, requested_end, effective_end, _ = _resolve_day_range(
        year,
        month,
        args,
        today=today,
    )
    days = ui.read_calendar_days(today=today)

    if effective_end < start_day:
        candidates: list[int] = []
    else:
        candidates = [
            d.day
            for d in days
            if not d.is_future
            and (args.include_completed or not d.is_completed)
            and start_day <= d.day <= effective_end
        ]

    candidates.sort(reverse=args.newest_first)
    if args.max_days is not None:
        candidates = candidates[: max(args.max_days, 0)]

    range_note = f"days {start_day}..{effective_end}"
    if args.end_day is not None and requested_end > effective_end:
        range_note = (
            f"days {start_day}..{effective_end} "
            f"(requested end {requested_end} capped at available day {effective_end})"
        )
    elif effective_end < start_day:
        range_note = f"days {start_day}..{requested_end} (no available days yet)"

    if args.include_completed:
        range_note = f"{range_note}, include_completed=True"

    logger.log(
        f"Calendar {month:02d}/{year} ({range_note}): "
        f"{len(candidates)} target day(s) -> {candidates}"
    )
    return year, month, candidates


def _ensure_on_calendar(ui: SolitaireUI, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    screen = ScreenState.UNKNOWN
    while time.monotonic() < deadline:
        screen = ui.detect_screen()
        if screen == ScreenState.DAILY_CALENDAR:
            return
        if screen == ScreenState.DAILY_DAY:
            ui.open_calendar_tab(timeout=timeout)
            return
        if screen != ScreenState.UNKNOWN:
            break
        time.sleep(0.25)
    raise SolitaireUIError(f"Expected DAILY_CALENDAR or DAILY_DAY, found {screen.value}.")


def _run_day_tiles(
    ui: SolitaireUI,
    client: object | None,
    *,
    day_label: str,
    day_num: int | None,
    config: RunnerConfig,
    logger: RunLogger,
    outcomes: list[PuzzleOutcome],
    max_challenges: int | None,
    run_started: float,
) -> bool:
    """Run remaining tiles on the current day view. Returns False to halt early."""
    attempted_indices: set[int] = set()

    while True:
        attempted_count = _count_attempted_outcomes(outcomes)
        if max_challenges is not None and attempted_count >= max_challenges:
            logger.log(f"Reached --max-challenges={max_challenges}; stopping.")
            return False

        screen = ui.detect_screen()
        if screen == ScreenState.DAILY_CALENDAR and day_num is not None:
            ui.select_calendar_day(day_num)
        elif screen != ScreenState.DAILY_DAY:
            raise SolitaireUIError(f"Unexpected screen {screen.value} during {day_label}.")

        tiles = ui.read_daily_challenges()
        pending = [t for t in tiles if t.index not in attempted_indices]
        if not pending:
            return True

        tile = pending[0]
        attempted_indices.add(tile.index)
        skip_reason = should_skip_tile(tile, config)
        label = _format_challenge_label(day_label, tile.index)

        if skip_reason is not None:
            logger.log(f"{label}: skipped ({skip_reason})")
            outcomes.append(
                PuzzleOutcome(
                    label=label,
                    game_mode=tile.game_mode,
                    challenge_type=tile.challenge_type,
                    difficulty=tile.difficulty,
                    goal_text="",
                    api_command="",
                    status="SKIPPED",
                    elapsed_s=0.0,
                    notes=skip_reason,
                )
            )
            continue

        run_num = attempted_count + 1
        completed_note = " [completed]" if tile.is_completed else ""
        logger.divider("-")
        logger.log(
            f"{label} (run #{run_num}): opening {tile.game_mode} | "
            f"{tile.challenge_type} | {tile.difficulty}{completed_note}"
        )

        puzzle_started = time.monotonic()
        try:
            ui.open_daily_challenge(tile.index)
        except SolitaireUIError as exc:
            status = "TIMED_OUT" if "timed out" in str(exc).lower() else "FAILED_TO_OPEN"
            outcomes.append(
                PuzzleOutcome(
                    label=label,
                    game_mode=tile.game_mode,
                    challenge_type=tile.challenge_type,
                    difficulty=tile.difficulty,
                    goal_text="",
                    api_command="",
                    status=status,
                    elapsed_s=time.monotonic() - puzzle_started,
                    notes=str(exc),
                    returned_to_hub=False,
                )
            )
            raise

        outcome = execute_open_popup_challenge(
            ui,
            client,
            label=label,
            tile_mode=tile.game_mode,
            tile_type=tile.challenge_type,
            tile_difficulty=tile.difficulty,
            config=config,
            logger=logger,
            puzzle_started=puzzle_started,
            run_started=run_started,
        )
        outcomes.append(outcome)

        if should_stop_after_outcome(outcome, config, logger):
            return False
        

def main() -> None:
    args = _parse_args()
    config = _build_config(args)
    ui = SolitaireUI()
    logger = RunLogger(Path(__file__).resolve().parent, "daily")
    outcomes: list[PuzzleOutcome] = []
    started = time.monotonic()

    try:
        logger.divider("=")
        logger.log(
            f"Starting Daily Challenge runner "
            f"(dry_run={config.dry_run}, include_completed={config.include_completed})"
        )
        _validate_day_args(args)
        ui.focus()
        start_screen = ui.detect_screen()
        logger.log(f"Detected start screen: {start_screen.value}")

        if start_screen not in {ScreenState.DAILY_CALENDAR, ScreenState.DAILY_DAY}:
            logger.log(
                "Error: open either the Daily Challenges Calendar tab or a specific Day tab first."
            )
            sys.exit(1)

        use_calendar = start_screen == ScreenState.DAILY_CALENDAR or _uses_calendar_args(args)
        if not use_calendar:
            with open_solvitaire_client(config, logger) as client:
                _run_day_tiles(
                    ui,
                    client,
                    day_label="Selected Day",
                    day_num=None,
                    config=config,
                    logger=logger,
                    outcomes=outcomes,
                    max_challenges=args.max_challenges,
                    run_started=started,
                )
            return

        if start_screen == ScreenState.DAILY_DAY:
            _ensure_on_calendar(ui)
        year, month, day_nums = _select_target_days(ui, args, logger)
        if not day_nums:
            return

        with open_solvitaire_client(config, logger) as client:
            for day_num in day_nums:
                _ensure_on_calendar(ui)
                ui.select_calendar_day(day_num)
                keep_going = _run_day_tiles(
                    ui,
                    client,
                    day_label=f"{year}-{month:02d}-{day_num:02d}",
                    day_num=day_num,
                    config=config,
                    logger=logger,
                    outcomes=outcomes,
                    max_challenges=args.max_challenges,
                    run_started=started,
                )
                if not keep_going:
                    break
    except KeyboardInterrupt:
        logger.log("Interrupted by user (Ctrl+C).")
    except Exception as exc:
        logger.log(f"Fatal error: {exc}")
        raise
    finally:
        write_run_summary(logger, outcomes, time.monotonic() - started)
        logger.close()


if __name__ == "__main__":
    main()
    