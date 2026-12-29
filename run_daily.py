from __future__ import annotations

import argparse
import sys
import time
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
    write_run_summary,
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automate Microsoft Solitaire Daily Challenges from the Calendar or Day view."
    )
    parser.add_argument("--day", type=int, help="Run only this day number in the visible month.")
    parser.add_argument("--start-day", type=int, help="Lowest day number to include (Calendar view).")
    parser.add_argument("--end-day", type=int, help="Highest day number to include (Calendar view).")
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
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to config.json containing solvitaire_exe_path (default: {DEFAULT_CONFIG_PATH}).",
    )
    parser.add_argument(
        "--exe-path",
        help="Optional override path to solvitairec.exe (overrides config.json).",
    )
    parser.add_argument("--win-timeout", type=float, default=12.0)
    parser.add_argument("--dismiss-timeout", type=float, default=35.0)
    return parser.parse_args()


def _build_config(args: argparse.Namespace) -> RunnerConfig:
    excluded = parse_csv_set(args.skip_types) or frozenset()
    return RunnerConfig(
        dry_run=args.dry_run,
        config_path=args.config,
        exe_path=args.exe_path,
        win_wait_timeout=args.win_timeout,
        win_dismiss_timeout=args.dismiss_timeout,
        allowed_modes=parse_csv_set(args.modes),
        excluded_types=excluded,
    )


def _select_target_days(
    ui: SolitaireUI,
    args: argparse.Namespace,
    logger: RunLogger,
) -> tuple[int, int, list[int]]:
    year, month = ui.read_calendar_month_year()
    days = ui.read_calendar_days()
    candidates = [d.day for d in days if not d.is_future and not d.is_completed]

    if args.day is not None:
        candidates = [d for d in candidates if d == args.day]
    if args.start_day is not None:
        candidates = [d for d in candidates if d >= args.start_day]
    if args.end_day is not None:
        candidates = [d for d in candidates if d <= args.end_day]

    candidates.sort(reverse=args.newest_first)
    if args.max_days is not None:
        candidates = candidates[: max(args.max_days, 0)]

    logger.log(
        f"Calendar {month:02d}/{year}: {len(candidates)} target day(s) -> {candidates}"
    )
    return year, month, candidates


def _ensure_on_calendar(ui: SolitaireUI) -> None:
    screen = ui.detect_screen()
    if screen == ScreenState.DAILY_CALENDAR:
        return
    if screen == ScreenState.DAILY_DAY:
        ui.open_calendar_tab()
        return
    raise SolitaireUIError(f"Expected DAILY_CALENDAR or DAILY_DAY, found {screen.value}.")


def _format_challenge_label(day_label: str, tile_index: int) -> str:
    """Format a Daily Challenge log label so '#' attaches to Challenge, not Day."""
    return f"{day_label} - Challenge #{tile_index}"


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
) -> bool:
    """Run remaining tiles on the current day view. Returns False to halt early."""
    attempted_indices: set[int] = set()

    while True:
        if max_challenges is not None and len(outcomes) >= max_challenges:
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
            continue

        run_num = len(outcomes) + 1
        logger.divider("-")
        logger.log(
            f"{label} (run #{run_num}): opening {tile.game_mode} | "
            f"{tile.challenge_type} | {tile.difficulty}"
        )
        ui.open_daily_challenge(tile.index)
        outcome = execute_open_popup_challenge(
            ui,
            client,
            label=label,
            tile_mode=tile.game_mode,
            tile_type=tile.challenge_type,
            tile_difficulty=tile.difficulty,
            config=config,
            logger=logger,
        )
        outcomes.append(outcome)

        if outcome.status == "FAILED_TO_WIN":
            logger.log("Stopping so you can inspect the current board and Solvitaire state.")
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
        logger.log(f"Starting Daily Challenge runner (dry_run={config.dry_run})")
        ui.focus()
        start_screen = ui.detect_screen()
        logger.log(f"Detected start screen: {start_screen.value}")

        if start_screen not in {ScreenState.DAILY_CALENDAR, ScreenState.DAILY_DAY}:
            logger.log(
                "Error: open either the Daily Challenges Calendar tab or a specific Day tab first."
            )
            sys.exit(1)

        with open_solvitaire_client(config, logger) as client:
            if start_screen == ScreenState.DAILY_DAY:
                _run_day_tiles(
                    ui,
                    client,
                    day_label="Selected Day",
                    day_num=None,
                    config=config,
                    logger=logger,
                    outcomes=outcomes,
                    max_challenges=args.max_challenges,
                )
            else:
                year, month, day_nums = _select_target_days(ui, args, logger)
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
    