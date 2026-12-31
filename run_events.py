from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from msft_ui import ChallengeTile, ScreenState, SolitaireUI, SolitaireUIError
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
        description="Automate Microsoft Solitaire Event challenges from the Events hub or modal."
    )
    parser.add_argument(
        "--only",
        help="Comma-separated challenge numbers to run (e.g. 3,4,7).",
    )
    parser.add_argument("--start-from", type=int, help="Lowest challenge number to include.")
    parser.add_argument("--end-at", type=int, help="Highest challenge number to include.")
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
        help="Select tiles, click PLAY!, log parsed Solvitaire commands, and click Cancel.",
    )
    parser.add_argument(
        "--stop-on-fail",
        action="store_true",
        help="Stop and leave the board/Solvitaire open when a puzzle fails instead of continuing.",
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


def _parse_number_set(raw: str | None) -> set[int] | None:
    if not raw:
        return None
    numbers: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        numbers.add(int(token))
    return numbers or None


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
        allowed_modes=parse_csv_set(args.modes),
        excluded_types=excluded,
    )


def _wait_for_event_hub_or_list(
    ui: SolitaireUI,
    *,
    timeout: float = 10.0,
    max_awards: int = 10,
    logger: RunLogger | None = None,
) -> ScreenState:
    """Dismiss Event Award popups and wait out transient UNKNOWN states."""
    deadline = time.monotonic() + timeout
    last_state = ScreenState.UNKNOWN
    dismissed_awards = 0

    while time.monotonic() < deadline:
        last_state = ui.detect_screen()
        if last_state == ScreenState.EVENT_AWARD:
            dismissed_awards += 1
            if dismissed_awards > max_awards:
                raise SolitaireUIError(
                    f"Dismissed more than {max_awards} Event Award popups; stopping."
                )
            ui.dismiss_event_award(timeout=timeout)
            if logger is not None:
                logger.log("  Dismissed Event Award popup.")
            deadline = time.monotonic() + timeout
            continue
        if last_state in {ScreenState.EVENTS_HUB, ScreenState.EVENT_CHALLENGE_LIST}:
            return last_state
        time.sleep(0.25)

    raise SolitaireUIError(
        f"Expected EVENTS_HUB or EVENT_CHALLENGE_LIST, found {last_state.value}."
    )


def _ensure_on_event_list(
    ui: SolitaireUI,
    *,
    timeout: float = 10.0,
    logger: RunLogger | None = None,
) -> None:
    screen = _wait_for_event_hub_or_list(ui, timeout=timeout, logger=logger)
    if screen == ScreenState.EVENT_CHALLENGE_LIST:
        return
    ui.open_event_challenge_list(timeout=timeout)


def _select_and_play_event_tile(
    ui: SolitaireUI,
    challenge_num: int,
    *,
    logger: RunLogger | None = None,
) -> tuple[ChallengeTile, ScreenState]:
    _ensure_on_event_list(ui, logger=logger)
    tiles = ui.read_event_challenges()
    tile = next(
        (
            t
            for t in tiles
            if (t.label_number if t.label_number is not None else t.index + 1) == challenge_num
        ),
        None,
    )
    if tile is None:
        raise SolitaireUIError(f"Event challenge #{challenge_num} not found in modal.")

    next_state = ui.select_event_challenge(challenge_num)
    if next_state != ScreenState.EVENTS_HUB:
        raise SolitaireUIError(
            f"Expected return to EVENTS_HUB after selecting #{challenge_num}, got {next_state.value}."
        )

    ui.wait_until(
        lambda: ui.read_event_hub().current_challenge_num == challenge_num,
        timeout=5.0,
        description=f"Events hub to show Challenge #{challenge_num}",
    )
    post_play_state = ui.click_event_play()
    return tile, post_play_state


def _filter_event_tiles(
    tiles: list[ChallengeTile],
    args: argparse.Namespace,
    only_nums: set[int] | None,
    config: RunnerConfig,
    logger: RunLogger,
) -> tuple[list[int], list[PuzzleOutcome]]:
    targets: list[int] = []
    skipped: list[PuzzleOutcome] = []
    for tile in tiles:
        num = tile.label_number if tile.label_number is not None else tile.index + 1
        if only_nums is not None and num not in only_nums:
            continue
        if args.start_from is not None and num < args.start_from:
            continue
        if args.end_at is not None and num > args.end_at:
            continue
        skip_reason = should_skip_tile(tile, config)
        if skip_reason is not None:
            if not tile.is_completed:
                logger.log(f"Event #{num}: skipped ({skip_reason})")
                skipped.append(
                    PuzzleOutcome(
                        label=f"Event #{num}",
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
        targets.append(num)
    return targets, skipped


def main() -> None:
    args = _parse_args()
    config = _build_config(args)
    only_nums = _parse_number_set(args.only)
    ui = SolitaireUI()
    logger = RunLogger(Path(__file__).resolve().parent, "events")
    outcomes: list[PuzzleOutcome] = []
    started = time.monotonic()

    try:
        logger.divider("=")
        logger.log(f"Starting Event runner (dry_run={config.dry_run})")
        ui.focus()
        start_screen = ui.detect_screen()
        logger.log(f"Detected start screen: {start_screen.value}")

        if start_screen not in {
            ScreenState.EVENTS_HUB,
            ScreenState.EVENT_CHALLENGE_LIST,
            ScreenState.EVENT_AWARD,
        }:
            logger.log(
                "Error: open the Events hub or the 'Choose a challenge' modal first."
            )
            sys.exit(1)

        _ensure_on_event_list(ui, logger=logger)
        initial_tiles = ui.read_event_challenges()
        tile_by_num = {
            (t.label_number if t.label_number is not None else t.index + 1): t
            for t in initial_tiles
        }
        targets, skipped_outcomes = _filter_event_tiles(
            initial_tiles, args, only_nums, config, logger
        )
        outcomes.extend(skipped_outcomes)
        if args.max_challenges is not None:
            targets = targets[: max(args.max_challenges, 0)]

        logger.log(f"Planned Event challenge(s): {targets}")
        if not targets:
            return

        with open_solvitaire_client(config, logger) as client:
            for challenge_num in targets:
                logger.divider("-")
                logger.log(f"Event #{challenge_num}: selecting tile and clicking PLAY!...")
                puzzle_started = time.monotonic()
                try:
                    tile, post_play_state = _select_and_play_event_tile(
                        ui,
                        challenge_num,
                        logger=logger,
                    )
                except SolitaireUIError as exc:
                    fallback = tile_by_num.get(challenge_num)
                    status = "TIMED_OUT" if "timed out" in str(exc).lower() else "FAILED_TO_OPEN"
                    outcomes.append(
                        PuzzleOutcome(
                            label=f"Event #{challenge_num}",
                            game_mode=fallback.game_mode if fallback else "",
                            challenge_type=fallback.challenge_type if fallback else "",
                            difficulty=fallback.difficulty if fallback else "",
                            goal_text="",
                            api_command="",
                            status=status,
                            elapsed_s=time.monotonic() - puzzle_started,
                            notes=str(exc),
                            returned_to_hub=False,
                        )
                    )
                    raise

                if post_play_state != ScreenState.CHALLENGE_OBJECTIVE:
                    logger.log(
                        f"Event #{challenge_num}: expected CHALLENGE_OBJECTIVE popup after PLAY!, "
                        f"got {post_play_state.value}. Stopping for inspection."
                    )
                    outcomes.append(
                        PuzzleOutcome(
                            label=f"Event #{challenge_num}",
                            game_mode=tile.game_mode,
                            challenge_type=tile.challenge_type,
                            difficulty=tile.difficulty,
                            goal_text="",
                            api_command="",
                            status="FAILED_TO_OPEN",
                            elapsed_s=time.monotonic() - puzzle_started,
                            notes=f"expected CHALLENGE_OBJECTIVE, got {post_play_state.value}",
                            returned_to_hub=False,
                        )
                    )
                    break

                outcome = execute_open_popup_challenge(
                    ui,
                    client,
                    label=f"Event #{challenge_num}",
                    tile_mode=tile.game_mode,
                    tile_type=tile.challenge_type,
                    tile_difficulty=tile.difficulty,
                    config=config,
                    logger=logger,
                    puzzle_started=puzzle_started,
                    run_started=started,
                )
                outcomes.append(outcome)

                if should_stop_after_outcome(outcome, config, logger):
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
    