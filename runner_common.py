from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from msft_ui import ChallengeTile, ScreenState, SolitaireUI, SolitaireUIError
from objective_parser import ObjectiveParseError, ParsedObjective, parse_objective


@dataclass(frozen=True)
class RunnerConfig:
    dry_run: bool = False
    base_url: str | None = None
    win_wait_timeout: float = 12.0
    win_dismiss_timeout: float = 35.0
    score_poll_timeout: float = 2.5
    board_settle_delay: float = 0.4
    allowed_modes: frozenset[str] | None = None
    excluded_types: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PuzzleOutcome:
    label: str
    game_mode: str
    challenge_type: str
    difficulty: str
    goal_text: str
    api_command: str
    status: str
    elapsed_s: float
    win_stats: dict[str, str] = field(default_factory=dict)
    notes: str = ""


class RunLogger:
    """Write timestamped run logs to both stdout and logs/<prefix>_<stamp>.log."""

    def __init__(self, base_dir: Path, prefix: str) -> None:
        logs_dir = base_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.path = logs_dir / f"{prefix}_{stamp}.log"
        self._fp = self.path.open("a", encoding="utf-8")

    def log(self, message: str = "") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {message}" if message else ""
        print(line)
        self._fp.write(line + "\n")
        self._fp.flush()

    def divider(self, char: str = "=", width: int = 72) -> None:
        raw = char * width
        print(raw)
        self._fp.write(raw + "\n")
        self._fp.flush()

    def close(self) -> None:
        self._fp.close()


def parse_csv_set(raw: str | None) -> frozenset[str] | None:
    if not raw:
        return None
    items = frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
    return items or None


def build_solvitaire_client(config: RunnerConfig) -> Any | None:
    if config.dry_run:
        return None
    from solvitaire_client import SolvitaireClient

    return SolvitaireClient(config.base_url) if config.base_url else SolvitaireClient()


def should_skip_tile(tile: ChallengeTile, config: RunnerConfig) -> str | None:
    if tile.is_completed:
        return "already completed"
    if config.allowed_modes is not None and tile.game_mode.lower() not in config.allowed_modes:
        return f"mode filtered out ({tile.game_mode})"
    ctype_lower = tile.challenge_type.lower()
    for excluded in config.excluded_types:
        if excluded in ctype_lower:
            return f"challenge type excluded ({tile.challenge_type})"
    return None


def read_start_score(
    ui: SolitaireUI,
    parsed: ParsedObjective,
    config: RunnerConfig,
    logger: RunLogger,
) -> int:
    if not parsed.needs_board_start_score:
        return 0

    deadline = time.monotonic() + config.score_poll_timeout
    last_label = ""
    last_score_text = ""

    while time.monotonic() < deadline:
        try:
            hud = ui.read_game_hud()
            last_label = hud.objective_label
            last_score_text = hud.score_text
            if hud.score_current is not None:
                logger.log(
                    f"  Board HUD: label={hud.objective_label!r} score={hud.score_text!r} "
                    f"-> start_score={hud.score_current}"
                )
                return hud.score_current
        except SolitaireUIError:
            pass
        time.sleep(0.25)

    logger.log(
        f"  Warning: could not parse live start score (label={last_label!r}, "
        f"score={last_score_text!r}); defaulting start_score=0."
    )
    return 0


def wait_for_win_overlay(ui: SolitaireUI, timeout: float) -> ScreenState | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = ui.detect_screen()
        if state in {ScreenState.LEVEL_UP, ScreenState.WIN_SCREEN}:
            return state
        time.sleep(0.3)
    return None


def execute_open_popup_challenge(
    ui: SolitaireUI,
    client: Any | None,
    *,
    label: str,
    tile_mode: str,
    tile_type: str,
    tile_difficulty: str,
    config: RunnerConfig,
    logger: RunLogger,
) -> PuzzleOutcome:
    """Parse popup_0, optionally dry-run, play board, invoke Solvitaire, and clear win modals."""
    started = time.monotonic()
    objective = ui.read_challenge_objective()
    game_mode = objective.game_mode or tile_mode
    difficulty = objective.difficulty or tile_difficulty

    logger.log(
        f"  Popup: mode={game_mode!r} | type={tile_type!r} | diff={difficulty!r} | "
        f"goal={objective.goal_text!r}"
    )

    try:
        parsed = parse_objective(objective.goal_text)
    except ObjectiveParseError as exc:
        logger.log(f"  Skipping unparseable objective: {exc}")
        ui.click_objective_cancel()
        return PuzzleOutcome(
            label=label,
            game_mode=game_mode,
            challenge_type=tile_type,
            difficulty=difficulty,
            goal_text=objective.goal_text,
            api_command="",
            status="SKIPPED_UNPARSEABLE",
            elapsed_s=time.monotonic() - started,
            notes=str(exc),
        )

    if config.dry_run:
        preview_cmd = parsed.to_api_command(start_score=0)
        suffix = " (start_score read after deal)" if parsed.needs_board_start_score else ""
        logger.log(f"  [DRY RUN] Would send: {preview_cmd}{suffix}")
        ui.click_objective_cancel()
        return PuzzleOutcome(
            label=label,
            game_mode=game_mode,
            challenge_type=tile_type,
            difficulty=difficulty,
            goal_text=objective.goal_text,
            api_command=preview_cmd,
            status="DRY_RUN",
            elapsed_s=time.monotonic() - started,
        )

    assert client is not None
    ui.click_objective_play()
    if config.board_settle_delay > 0:
        time.sleep(config.board_settle_delay)

    start_score = read_start_score(ui, parsed, config, logger)
    api_cmd = parsed.to_api_command(start_score=start_score)
    logger.log(f"  Sending to Solvitaire: {api_cmd}")

    parsed.apply_to_client(client, start_score=start_score)
    logger.log("  Running solve_and_wait()...")
    client.solve_and_wait()

    overlay = wait_for_win_overlay(ui, config.win_wait_timeout)
    if overlay is None:
        hud_note = ""
        try:
            hud = ui.read_game_hud()
            hud_note = f"label={hud.objective_label!r}, score={hud.score_text!r}"
        except SolitaireUIError:
            hud_note = f"screen={ui.detect_screen().value}"
        logger.log(f"  Did not reach win screen after solve ({hud_note}).")
        return PuzzleOutcome(
            label=label,
            game_mode=game_mode,
            challenge_type=tile_type,
            difficulty=difficulty,
            goal_text=objective.goal_text,
            api_command=api_cmd,
            status="FAILED_TO_WIN",
            elapsed_s=time.monotonic() - started,
            notes=hud_note,
        )

    win_info = ui.dismiss_win_and_level_up(timeout=config.win_dismiss_timeout)
    elapsed = time.monotonic() - started
    points = win_info.stats.get("Points Earned", "n/a")
    logger.log(
        f"  Completed in {elapsed:.1f}s | level={win_info.level_number} | points={points}"
    )
    return PuzzleOutcome(
        label=label,
        game_mode=game_mode,
        challenge_type=tile_type,
        difficulty=difficulty,
        goal_text=objective.goal_text,
        api_command=api_cmd,
        status="COMPLETED",
        elapsed_s=elapsed,
        win_stats=win_info.stats,
    )


def write_run_summary(
    logger: RunLogger,
    outcomes: list[PuzzleOutcome],
    total_elapsed_s: float,
) -> None:
    logger.divider("=")
    counts = Counter(item.status for item in outcomes)
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"
    logger.log(f"Run finished in {total_elapsed_s:.1f}s | {len(outcomes)} puzzle(s) | {summary}")
    for item in outcomes:
        note = f" | {item.notes}" if item.notes else ""
        logger.log(
            f"  {item.label}: {item.status} ({item.elapsed_s:.1f}s) | "
            f"{item.game_mode} {item.challenge_type} | {item.api_command or item.goal_text}{note}"
        )
    logger.log(f"Log file: {logger.path}")
    logger.divider("=")
    