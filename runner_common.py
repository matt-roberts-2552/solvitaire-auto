from __future__ import annotations
from statistics import fmean

import json
import re
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from msft_ui import ChallengeTile, ScreenState, SolitaireUI, SolitaireUIError
from objective_parser import ObjectiveParseError, ParsedObjective, parse_objective

if TYPE_CHECKING:
    from solvitaire_client import SolvitaireConfig

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
DEFAULT_WIN_POLL_INTERVAL = 1.0
DEFAULT_WIN_OVERLAY_GRACE_SEC = 2.0
OVERLAY_RESET_MISSES = 3
WIN_OVERLAY_STATES = frozenset(
    {
        ScreenState.LEVEL_UP,
        ScreenState.REWARD_UNLOCKED,
        ScreenState.WIN_SCREEN,
    }
)
_REDUNDANT_CHALLENGE_SUFFIX_RE = re.compile(r"\s*-\s*Challenge\s+#\d+$", re.IGNORECASE)
_LARGE_INT_RE = re.compile(r"(?<![\w.,-])(\d{4,})(?![\w.,-])")
FAILURE_STATUSES = frozenset(
    {"FAILED_TO_WIN", "TIMED_OUT", "FAILED_TO_OPEN", "FAILED_TO_DISMISS"}
)

@dataclass(frozen=True)
class EndGameTimings:
    win_wait_timeout: float
    win_dismiss_timeout: float
    level_up_dismiss_timeout: float
    win_screen_close_timeout: float
    exit_game_timeout: float
    exit_game_retry_interval: float
    exit_game_max_attempts: int


@dataclass(frozen=True)
class RunnerConfig:
    dry_run: bool = False
    config_path: Path = DEFAULT_CONFIG_PATH
    exe_path: str | None = None
    win_wait_timeout: float | None = None
    win_dismiss_timeout: float | None = None
    level_up_dismiss_timeout: float | None = None
    win_screen_close_timeout: float | None = None
    score_poll_timeout: float = 2.5
    board_settle_delay: float = 0.4
    exit_game_timeout: float | None = None
    exit_game_retry_interval: float | None = None
    exit_game_max_attempts: int | None = None
    stop_on_fail: bool = False
    win_poll_interval: float | None = None
    win_overlay_grace_sec: float | None = None
    allowed_modes: frozenset[str] | None = None
    excluded_types: frozenset[str] = frozenset()
    excluded_mode_types: frozenset[tuple[str, str]] | None = None
    excluded_mode_difficulties: frozenset[tuple[str, str]] | None = None
    apply_daily_filters: bool = False
    include_completed: bool = False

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
    returned_to_hub: bool = True


@dataclass(frozen=True)
class SolveMonitorOutcome:
    completed_via_wait: bool
    aborted_on_overlay: ScreenState | None = None
    solve_res: Any = None
    wait_res: Any = None
    final_status: Any = None
    elapsed_s: float = 0.0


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


class SolvitaireStreamLogger:
    """Thread-safe line logger for raw solvitairec.exe stdout/stderr chunks."""

    def __init__(self, log_path: Path) -> None:
        self.path = log_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = self.path.open("a", encoding="utf-8")
        self._lock = threading.Lock()
        self._partial = ""

    def write_chunk(self, chunk: str) -> None:
        if not chunk:
            return
        normalized = chunk.replace("\r\n", "\n").replace("\r", "\n")
        with self._lock:
            data = self._partial + normalized
            lines = data.split("\n")
            self._partial = lines.pop()
            for line in lines:
                self._write_line_locked(line)

    def _write_line_locked(self, line: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self._fp.write(f"[{ts}] {line}\n")
        self._fp.flush()

    def close(self) -> None:
        with self._lock:
            if self._partial:
                self._write_line_locked(self._partial)
                self._partial = ""
            self._fp.close()


def parse_csv_set(raw: str | None) -> frozenset[str] | None:
    if not raw:
        return None
    items = frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
    return items or None


def _summarize_raw_output(raw: str, max_len: int = 240) -> str:
    """Collapse whitespace in Solvitaire command output for single-line logs."""
    collapsed = " ".join(raw.split())
    if not collapsed:
        return "<empty>"
    if len(collapsed) <= max_len:
        return collapsed
    return f"{collapsed[:max_len]}..."


def _parse_timing_value(
    raw_value: object,
    field_name: str,
    default: float,
    *,
    allow_zero: bool,
) -> float:
    if raw_value is None:
        return default
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        raise ValueError(f"{field_name} must be a number, got {type(raw_value).__name__}.")
    value = float(raw_value)
    if allow_zero and value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}.")
    if not allow_zero and value <= 0:
        raise ValueError(f"{field_name} must be > 0, got {value}.")
    return value


def _load_config_json(config_path: Path) -> dict[str, Any]:
    """Load config.json as a dict, returning an empty dict if the file does not exist."""
    config_file = config_path.expanduser().resolve()
    if not config_file.is_file():
        return {}
    loaded = json.loads(config_file.read_text(encoding="utf-8-sig"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected a JSON object in {config_file}.")
    return loaded


def _parse_mode_string_map(
    raw_value: object,
    config_path: Path,
    *,
    key_name: str,
    value_label: str,
    example: str,
) -> frozenset[tuple[str, str]]:
    """Parse a JSON mapping of game mode -> list of normalized strings."""
    if raw_value is None:
        return frozenset()
    if not isinstance(raw_value, dict):
        raise ValueError(
            f"{key_name} in {config_path} must be a JSON object mapping game mode "
            f"to a list of {value_label} (e.g. {example})."
        )

    pairs: set[tuple[str, str]] = set()
    for raw_mode, raw_items in raw_value.items():
        if not isinstance(raw_mode, str) or not raw_mode.strip():
            raise ValueError(
                f"Invalid game mode key {raw_mode!r} in {key_name} ({config_path})."
            )
        if not isinstance(raw_items, list):
            raise ValueError(
                f"{key_name}[{raw_mode!r}] in {config_path} must be a list of strings."
            )
        mode_norm = raw_mode.strip().lower()
        for raw_item in raw_items:
            if not isinstance(raw_item, str) or not raw_item.strip():
                raise ValueError(
                    f"Invalid {value_label} entry {raw_item!r} in "
                    f"{key_name}[{raw_mode!r}] ({config_path})."
                )
            pairs.add((mode_norm, raw_item.strip().lower()))
    return frozenset(pairs)


def _parse_skip_mode_types(
    raw_value: object,
    config_path: Path,
) -> frozenset[tuple[str, str]]:
    """Parse skip_mode_types mapping (e.g. {'spider': ['score']}) into normalized pairs."""
    return _parse_mode_string_map(
        raw_value,
        config_path,
        key_name="skip_mode_types",
        value_label="challenge type substrings",
        example='{"spider": ["score"]}',
    )


def _parse_skip_mode_difficulties(
    raw_value: object,
    config_path: Path,
) -> frozenset[tuple[str, str]]:
    """Parse daily_skip_mode_difficulties into normalized (mode, difficulty) pairs."""
    return _parse_mode_string_map(
        raw_value,
        config_path,
        key_name="daily_skip_mode_difficulties",
        value_label="difficulty names (or '*' for all)",
        example='{"tripeaks": ["easy", "medium", "hard"]}',
    )


def _resolve_skip_mode_difficulties(config: RunnerConfig) -> frozenset[tuple[str, str]]:
    if config.excluded_mode_difficulties is not None:
        return config.excluded_mode_difficulties
    if not config.apply_daily_filters:
        return frozenset()
    resolved_path = config.config_path.expanduser().resolve()
    data = _load_config_json(resolved_path)
    return _parse_skip_mode_difficulties(
        data.get("daily_skip_mode_difficulties"),
        resolved_path,
    )


def _find_mode_difficulty_exclusion(
    mode_lower: str,
    difficulty_lower: str,
    excluded_mode_difficulties: frozenset[tuple[str, str]],
) -> str | None:
    """Return 'wildcard' or 'exact' when (mode, difficulty) matches an exclusion rule."""
    if (mode_lower, "*") in excluded_mode_difficulties:
        return "wildcard"
    if (mode_lower, difficulty_lower) in excluded_mode_difficulties:
        return "exact"
    return None


def _resolve_skip_mode_types(config: RunnerConfig) -> frozenset[tuple[str, str]]:
    if config.excluded_mode_types is not None:
        return config.excluded_mode_types
    resolved_path = config.config_path.expanduser().resolve()
    data = _load_config_json(resolved_path)
    return _parse_skip_mode_types(data.get("skip_mode_types"), resolved_path)


def _resolve_monitor_timings(config: RunnerConfig) -> tuple[float, float]:
    """Load blanket win-overlay polling settings from config.json with optional overrides."""
    data = _load_config_json(config.config_path)

    poll_raw = (
        config.win_poll_interval
        if config.win_poll_interval is not None
        else data.get("win_poll_interval")
    )
    grace_raw = (
        config.win_overlay_grace_sec
        if config.win_overlay_grace_sec is not None
        else data.get("win_overlay_grace_sec")
    )
    poll_interval = _parse_timing_value(
        poll_raw,
        "win_poll_interval",
        DEFAULT_WIN_POLL_INTERVAL,
        allow_zero=False,
    )
    overlay_grace_sec = _parse_timing_value(
        grace_raw,
        "win_overlay_grace_sec",
        DEFAULT_WIN_OVERLAY_GRACE_SEC,
        allow_zero=True,
    )
    return poll_interval, overlay_grace_sec


def _build_solvitaire_config(config: RunnerConfig) -> SolvitaireConfig:
    """Load SolvitaireConfig from config.json and apply optional --exe-path override."""
    from solvitaire_client import load_config

    solv_cfg = load_config(config.config_path)
    if config.exe_path:
        override_exe = Path(config.exe_path).expanduser().resolve()
        solv_cfg = replace(solv_cfg, solvitaire_exe_path=override_exe)
    return solv_cfg


def _initialize_client_session(client: Any, logger: RunLogger | None, *, prefix: str) -> None:
    init_status = client.setup_msft_mode()
    if logger is not None:
        logger.log(
            f"{prefix} "
            f"(mode=msft, tracelevel={client.trace_level}, "
            f"status={init_status.status.value}, "
            f"pause_mode={init_status.pause_mode})"
        )


def _ensure_client_running(client: Any, logger: RunLogger) -> None:
    """Restart solvitairec.exe if an earlier win-overlay abort stopped it."""
    if client.is_running:
        return
    logger.log("  Restarting SolvitaireClient after previous abort...")
    client.start()
    _initialize_client_session(client, logger, prefix="  Solvitaire re-initialized")


@contextmanager
def open_solvitaire_client(
    config: RunnerConfig,
    logger: RunLogger | None = None,
) -> Iterator[Any | None]:
    """Yield an initialized SolvitaireClient using config.json and live stdout logging."""
    if config.dry_run:
        yield None
        return

    # Fail fast before launching solvitairec.exe if required timeout keys are missing/invalid.
    resolve_end_game_timings(config)

    from solvitaire_client import SolvitaireClient

    solv_cfg = _build_solvitaire_config(config)
    stream_logger: SolvitaireStreamLogger | None = None
    if logger is not None:
        trace_path = logger.path.with_name(f"solvitaire_{logger.path.name}")
        stream_logger = SolvitaireStreamLogger(trace_path)
        logger.log(f"Starting SolvitaireClient: {solv_cfg.solvitaire_exe_path}")
        logger.log(f"Solvitaire live trace log: {trace_path}")

    on_chunk = stream_logger.write_chunk if stream_logger is not None else None
    try:
        with SolvitaireClient.from_config(solv_cfg, on_chunk=on_chunk) as client:
            _initialize_client_session(client, logger, prefix="Solvitaire initialized")
            yield client
    finally:
        # Close after SolvitaireClient.__exit__ has joined the reader thread.
        if stream_logger is not None:
            stream_logger.close()


def should_skip_tile(tile: ChallengeTile, config: RunnerConfig) -> str | None:
    if tile.is_completed and not config.include_completed:
        return "already completed"
    mode_lower = tile.game_mode.lower()
    if config.allowed_modes is not None and mode_lower not in config.allowed_modes:
        return f"mode filtered out ({tile.game_mode})"
    ctype_lower = tile.challenge_type.lower()
    for excluded in config.excluded_types:
        if excluded in ctype_lower:
            return f"challenge type excluded ({tile.challenge_type})"
    for excluded_mode, excluded_type in _resolve_skip_mode_types(config):
        if excluded_mode == mode_lower and excluded_type in ctype_lower:
            return f"mode/type excluded ({tile.game_mode} {tile.challenge_type})"
    difficulty_lower = tile.difficulty.strip().lower()
    diff_match = _find_mode_difficulty_exclusion(
        mode_lower,
        difficulty_lower,
        _resolve_skip_mode_difficulties(config),
    )
    if diff_match == "wildcard":
        return f"mode excluded ({tile.game_mode})"
    if diff_match == "exact":
        return f"mode/difficulty excluded ({tile.game_mode} {tile.difficulty})"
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


def _poll_screen_state(ui: SolitaireUI) -> tuple[ScreenState | None, str | None]:
    """Return the current ScreenState or an error message if UIA detection fails."""
    try:
        return ui.detect_screen(), None
    except SolitaireUIError as exc:
        return None, str(exc)


def _describe_screen_poll(state: ScreenState | None, error: str | None) -> str:
    if error is not None:
        return f"error={error!r}"
    return f"screen={state.value}" if state is not None else "screen=None"


def _detect_win_overlay(ui: SolitaireUI) -> ScreenState | None:
    state, _ = _poll_screen_state(ui)
    return state if state in WIN_OVERLAY_STATES else None


def wait_for_win_overlay(ui: SolitaireUI, timeout: float) -> ScreenState | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        overlay = _detect_win_overlay(ui)
        if overlay is not None:
            return overlay
        time.sleep(0.3)
    return None


def _wait_for_solve_or_win_overlay(
    ui: SolitaireUI,
    client: Any,
    *,
    poll_interval: float,
    overlay_grace_sec: float,
    logger: RunLogger,
) -> SolveMonitorOutcome:
    """Run solve(), wait in a background thread, and abort if a win overlay persists."""
    solve_started = time.monotonic()
    solve_res = client.solve()

    done_event = threading.Event()
    wait_box: dict[str, Any] = {"result": None, "error": None}

    def _run_wait() -> None:
        try:
            wait_box["result"] = client.wait()
        except BaseException as exc:
            wait_box["error"] = exc
        finally:
            done_event.set()

    wait_thread = threading.Thread(
        target=_run_wait,
        name="solvitaire-wait",
        daemon=True,
    )
    wait_thread.start()

    overlay_seen_at: float | None = None
    overlay_state: ScreenState | None = None
    overlay_miss_count = 0

    try:
        while not done_event.is_set():
            state, poll_error = _poll_screen_state(ui)
            current_overlay = state if state in WIN_OVERLAY_STATES else None
            now = time.monotonic()

            if current_overlay is None:
                if overlay_seen_at is not None:
                    overlay_miss_count += 1
                    poll_desc = _describe_screen_poll(state, poll_error)
                    prev_name = overlay_state.value if overlay_state is not None else "UNKNOWN"
                    if overlay_miss_count < OVERLAY_RESET_MISSES:
                        logger.log(
                            f"  Win overlay ({prev_name}) momentarily missing ({poll_desc}, "
                            f"miss {overlay_miss_count}/{OVERLAY_RESET_MISSES}); "
                            "keeping abort timer running."
                        )
                    else:
                        logger.log(
                            f"  Win overlay ({prev_name}) cleared for {overlay_miss_count} "
                            f"consecutive polls ({poll_desc}); resetting abort timer."
                        )
                        overlay_seen_at = None
                        overlay_state = None
                        overlay_miss_count = 0
            else:
                overlay_miss_count = 0
                if overlay_seen_at is None:
                    overlay_seen_at = now
                    overlay_state = current_overlay
                    logger.log(
                        f"  Detected {current_overlay.value} while Solvitaire is still active; "
                        f"waiting up to {overlay_grace_sec:.1f}s for clean exit..."
                    )
                elif overlay_state != current_overlay:
                    held_so_far = now - overlay_seen_at
                    prev_name = overlay_state.value if overlay_state is not None else "UNKNOWN"
                    logger.log(
                        f"  Win overlay transitioned {prev_name} -> {current_overlay.value} "
                        f"(held {held_so_far:.1f}s/{overlay_grace_sec:.1f}s)."
                    )
                    overlay_state = current_overlay

                if now - overlay_seen_at >= overlay_grace_sec:
                    held_for = now - overlay_seen_at
                    logger.log(
                        f"  {overlay_state.value} persisted for {held_for:.1f}s while "
                        "Solvitaire stayed active; aborting solvitairec.exe to break menu loop."
                    )
                    client.abort()
                    wait_thread.join(timeout=2.0)
                    return SolveMonitorOutcome(
                        completed_via_wait=False,
                        aborted_on_overlay=overlay_state,
                        solve_res=solve_res,
                        elapsed_s=time.monotonic() - solve_started,
                    )

            done_event.wait(timeout=poll_interval)
    except BaseException:
        if not done_event.is_set():
            client.abort()
            wait_thread.join(timeout=2.0)
        raise

    wait_thread.join(timeout=1.0)
    if wait_box["error"] is not None:
        raise wait_box["error"]

    final_status = client.status()
    return SolveMonitorOutcome(
        completed_via_wait=True,
        solve_res=solve_res,
        wait_res=wait_box["result"],
        final_status=final_status,
        elapsed_s=time.monotonic() - solve_started,
    )


def _handle_failed_solve(
    ui: SolitaireUI,
    client: Any,
    *,
    label: str,
    game_mode: str,
    tile_type: str,
    difficulty: str,
    goal_text: str,
    api_cmd: str,
    started: float,
    full_note: str,
    config: RunnerConfig,
    end_timings: EndGameTimings,
    logger: RunLogger,
    run_started: float | None = None,
) -> PuzzleOutcome:
    """Abort stuck solver and exit back to the hub/day view unless stop_on_fail is set."""
    logger.log(f"  Did not reach win screen after solve ({full_note}).")
    if config.stop_on_fail:
        logger.log("  --stop-on-fail is set; leaving board and Solvitaire open for inspection.")
        return PuzzleOutcome(
            label=label,
            game_mode=game_mode,
            challenge_type=tile_type,
            difficulty=difficulty,
            goal_text=goal_text,
            api_command=api_cmd,
            status="FAILED_TO_WIN",
            elapsed_s=time.monotonic() - started,
            notes=full_note,
            returned_to_hub=False,
        )

    logger.log(
        f"  Aborting solvitairec.exe and exiting failed puzzle "
        f"(timeout={end_timings.exit_game_timeout:.1f}s, "
        f"retry={end_timings.exit_game_retry_interval:.1f}s, "
        f"max_attempts={end_timings.exit_game_max_attempts})..."
    )
    client.abort()
    exit_started = time.monotonic()
    try:
        landed_state = ui.exit_current_game(
            timeout=end_timings.exit_game_timeout,
            retry_interval=end_timings.exit_game_retry_interval,
            max_attempts=end_timings.exit_game_max_attempts,
        )
    except SolitaireUIError as exc:
        exit_elapsed_s = time.monotonic() - exit_started
        logger.log(
            f"  Warning: failed to exit puzzle back to hub after "
            f"{format_duration(exit_elapsed_s)} ({exc})."
        )
        return PuzzleOutcome(
            label=label,
            game_mode=game_mode,
            challenge_type=tile_type,
            difficulty=difficulty,
            goal_text=goal_text,
            api_command=api_cmd,
            status="FAILED_TO_WIN",
            elapsed_s=time.monotonic() - started,
            notes=f"{full_note}; exit_error={exc}",
            returned_to_hub=False,
        )
    exit_elapsed_s = time.monotonic() - exit_started

    if landed_state in WIN_OVERLAY_STATES:
        logger.log(
            f"  Detected late {landed_state.value} while exiting "
            f"(exit took {format_duration(exit_elapsed_s)}); dismissing win overlays "
            f"(total={end_timings.win_dismiss_timeout:.1f}s, "
            f"level_up={end_timings.level_up_dismiss_timeout:.1f}s, "
            f"win_close={end_timings.win_screen_close_timeout:.1f}s)..."
        )
        dismiss_started = time.monotonic()
        try:
            win_info = ui.dismiss_win_and_level_up(
                timeout=end_timings.win_dismiss_timeout,
                level_up_timeout=end_timings.level_up_dismiss_timeout,
                win_close_timeout=end_timings.win_screen_close_timeout,
            )
        except SolitaireUIError as exc:
            dismiss_elapsed_s = time.monotonic() - dismiss_started
            elapsed = time.monotonic() - started
            status = "TIMED_OUT" if "timed out" in str(exc).lower() else "FAILED_TO_DISMISS"
            logger.log(
                f"  Failed to dismiss late win overlays after "
                f"{format_duration(dismiss_elapsed_s)}: {exc}"
            )
            return PuzzleOutcome(
                label=label,
                game_mode=game_mode,
                challenge_type=tile_type,
                difficulty=difficulty,
                goal_text=goal_text,
                api_command=api_cmd,
                status=status,
                elapsed_s=elapsed,
                notes=f"late_{landed_state.value.lower()}; dismiss_error={exc}",
                returned_to_hub=False,
            )

        dismiss_elapsed_s = time.monotonic() - dismiss_started
        elapsed = time.monotonic() - started
        points = win_info.stats.get("Points Earned", "n/a")
        logger.log(f"  Dismissed late win overlays in {format_duration(dismiss_elapsed_s)}")
        logger.log(
            f"  Completed (late win) in {format_duration(elapsed)}"
            f"{_format_total_runtime_suffix(run_started)} | "
            f"level={win_info.level_number} | points={points}"
        )
        return PuzzleOutcome(
            label=label,
            game_mode=game_mode,
            challenge_type=tile_type,
            difficulty=difficulty,
            goal_text=goal_text,
            api_command=api_cmd,
            status="COMPLETED",
            elapsed_s=elapsed,
            win_stats=win_info.stats,
            notes=f"late_{landed_state.value.lower()}",
            returned_to_hub=True,
        )

    logger.log(
        f"  Exited failed puzzle to {landed_state.value} in "
        f"{format_duration(exit_elapsed_s)}; continuing run."
    )
    return PuzzleOutcome(
        label=label,
        game_mode=game_mode,
        challenge_type=tile_type,
        difficulty=difficulty,
        goal_text=goal_text,
        api_command=api_cmd,
        status="FAILED_TO_WIN",
        elapsed_s=time.monotonic() - started,
        notes=f"{full_note}; exited_to={landed_state.value}",
        returned_to_hub=True,
    )


def should_stop_after_outcome(
    outcome: PuzzleOutcome,
    config: RunnerConfig,
    logger: RunLogger,
) -> bool:
    """Return True when the runner should halt after this puzzle outcome."""
    if outcome.status not in FAILURE_STATUSES:
        return False
    if config.stop_on_fail:
        logger.log("Stopping due to --stop-on-fail.")
        return True
    if not outcome.returned_to_hub:
        logger.log("Stopping because runner could not exit back to the hub safely.")
        return True
    return False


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
    puzzle_started: float | None = None,
    run_started: float | None = None,
) -> PuzzleOutcome:
    """Parse popup_0, optionally dry-run, play board, monitor Solvitaire, and clear win modals."""
    started = time.monotonic() if puzzle_started is None else puzzle_started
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
        open_elapsed_s = time.monotonic() - started
        logger.log(
            f"  Skipping unparseable objective after {format_duration(open_elapsed_s)}: {exc}"
        )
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

    open_elapsed_s = time.monotonic() - started
    logger.log(f"  Opened & parsed objective in {format_duration(open_elapsed_s)}")

    if config.dry_run:
        preview_cmd = parsed.to_api_command(start_score=0)
        suffix = " (start_score read after deal)" if parsed.needs_board_start_score else ""
        logger.log(f"  [DRY RUN] Would send: {preview_cmd}{suffix}")
        ui.click_objective_cancel()
        elapsed = time.monotonic() - started
        logger.log(
            f"  [DRY RUN] Finished in {format_duration(elapsed)}"
            f"{_format_total_runtime_suffix(run_started)}"
        )
        return PuzzleOutcome(
            label=label,
            game_mode=game_mode,
            challenge_type=tile_type,
            difficulty=difficulty,
            goal_text=objective.goal_text,
            api_command=preview_cmd,
            status="DRY_RUN",
            elapsed_s=elapsed,
        )

    assert client is not None
    poll_interval, overlay_grace_sec = _resolve_monitor_timings(config)
    end_timings = resolve_end_game_timings(config)

    deal_started = time.monotonic()
    _ensure_client_running(client, logger)
    ui.click_objective_play()
    if config.board_settle_delay > 0:
        time.sleep(config.board_settle_delay)

    start_score = read_start_score(ui, parsed, config, logger)
    api_cmd = parsed.to_api_command(start_score=start_score)
    logger.log(f"  Sending to Solvitaire: {api_cmd}")
    parsed.apply_to_client(client, start_score=start_score)
    deal_elapsed_s = time.monotonic() - deal_started
    logger.log(f"  Board ready & commands applied in {format_duration(deal_elapsed_s)}")

    logger.log(
        f"  Running solve() with win-overlay monitor "
        f"(poll={poll_interval:.1f}s, grace={overlay_grace_sec:.1f}s)..."
    )
    monitor = _wait_for_solve_or_win_overlay(
        ui,
        client,
        poll_interval=poll_interval,
        overlay_grace_sec=overlay_grace_sec,
        logger=logger,
    )

    completion_note = ""
    if monitor.aborted_on_overlay is not None:
        logger.log(
            f"  solve() aborted after {format_duration(monitor.elapsed_s)} on persistent "
            f"{monitor.aborted_on_overlay.value} | "
            f"solve={_summarize_raw_output(monitor.solve_res.raw)!r}"
        )
        completion_note = f"aborted_on_{monitor.aborted_on_overlay.value.lower()}"
    else:
        logger.log(
            f"  wait() returned after {format_duration(monitor.elapsed_s)} | "
            f"solve={_summarize_raw_output(monitor.solve_res.raw)!r} | "
            f"wait={_summarize_raw_output(monitor.wait_res.raw)!r} | "
            f"status={monitor.final_status.status.value} "
            f"(pause_mode={monitor.final_status.pause_mode})"
        )
        win_wait_started = time.monotonic()
        overlay = wait_for_win_overlay(ui, end_timings.win_wait_timeout)
        win_wait_elapsed_s = time.monotonic() - win_wait_started
        if overlay is None:
            logger.log(
                f"  Win overlay wait timed out after {format_duration(win_wait_elapsed_s)} "
                f"(timeout={end_timings.win_wait_timeout:.1f}s)"
            )
            hud_note = ""
            try:
                hud = ui.read_game_hud()
                hud_note = f"label={hud.objective_label!r}, score={hud.score_text!r}"
            except SolitaireUIError:
                hud_note = f"screen={ui.detect_screen().value}"
            full_note = (
                f"{hud_note}, status={monitor.final_status.status.value}, "
                f"pause_mode={monitor.final_status.pause_mode}, "
                f"wait={_summarize_raw_output(monitor.wait_res.raw)!r}"
            )
            return _handle_failed_solve(
                ui,
                client,
                label=label,
                game_mode=game_mode,
                tile_type=tile_type,
                difficulty=difficulty,
                goal_text=objective.goal_text,
                api_cmd=api_cmd,
                started=started,
                full_note=full_note,
                config=config,
                end_timings=end_timings,
                logger=logger,
                run_started=run_started,
            )
        logger.log(
            f"  Detected {overlay.value} after {format_duration(win_wait_elapsed_s)}"
        )

    logger.log(
        f"  Dismissing win/level-up overlays "
        f"(total={end_timings.win_dismiss_timeout:.1f}s, "
        f"level_up={end_timings.level_up_dismiss_timeout:.1f}s, "
        f"win_close={end_timings.win_screen_close_timeout:.1f}s)..."
    )
    dismiss_started = time.monotonic()
    try:
        win_info = ui.dismiss_win_and_level_up(
            timeout=end_timings.win_dismiss_timeout,
            level_up_timeout=end_timings.level_up_dismiss_timeout,
            win_close_timeout=end_timings.win_screen_close_timeout,
        )
    except SolitaireUIError as exc:
        dismiss_elapsed_s = time.monotonic() - dismiss_started
        elapsed = time.monotonic() - started
        status = "TIMED_OUT" if "timed out" in str(exc).lower() else "FAILED_TO_DISMISS"
        logger.log(
            f"  Failed to dismiss win/level-up overlays after "
            f"{format_duration(dismiss_elapsed_s)}: {exc}"
        )
        note = (
            f"{completion_note}; dismiss_error={exc}"
            if completion_note
            else f"dismiss_error={exc}"
        )
        return PuzzleOutcome(
            label=label,
            game_mode=game_mode,
            challenge_type=tile_type,
            difficulty=difficulty,
            goal_text=objective.goal_text,
            api_command=api_cmd,
            status=status,
            elapsed_s=elapsed,
            notes=note,
            returned_to_hub=False,
        )

    dismiss_elapsed_s = time.monotonic() - dismiss_started
    elapsed = time.monotonic() - started
    points = win_info.stats.get("Points Earned", "n/a")
    logger.log(f"  Dismissed win/level-up overlays in {format_duration(dismiss_elapsed_s)}")
    logger.log(
        f"  Completed in {format_duration(elapsed)}"
        f"{_format_total_runtime_suffix(run_started)} | "
        f"level={win_info.level_number} | points={points}"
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
        notes=completion_note,
    )


def write_run_summary(
    logger: RunLogger,
    outcomes: list[PuzzleOutcome],
    total_elapsed_s: float,
) -> None:
    logger.divider("=")
    counts = Counter(item.status for item in outcomes)
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"
    logger.log(
        f"Grand total runtime: {format_duration(total_elapsed_s)} | "
        f"{len(outcomes)} puzzle(s) | {summary}"
    )

    grouped, excluded = _group_outcomes_for_summary(outcomes)

    logger.log("Average Runtime by Game Mode (completed only):")
    if not grouped:
        logger.log("  (none)")
    else:
        for mode_key in sorted(grouped):
            mode_bucket = grouped[mode_key]
            avg_text = _format_avg_header(
                mode_bucket["completed_times"],
                mode_bucket["excluded_count"],
            )
            logger.log(f"  {mode_bucket['display']}: {avg_text}")

    logger.log("Runtimes by Game Mode and Challenge (completed runs averaged):")
    if not grouped:
        logger.log("  (none)")
    else:
        for mode_key in sorted(grouped):
            mode_bucket = grouped[mode_key]
            logger.log(f"  {mode_bucket['display']}")
            for type_key in sorted(mode_bucket["challenges"]):
                type_bucket = mode_bucket["challenges"][type_key]
                avg_text = _format_avg_header(
                    type_bucket["completed_times"],
                    len(type_bucket["excluded_items"]),
                )
                logger.log(f"    {type_bucket['display']}: {avg_text}")
                for item in type_bucket["completed_items"]:
                    logger.log(_format_summary_entry_line(item))
                for item in type_bucket["excluded_items"]:
                    logger.log(_format_summary_entry_line(item))

    logger.log("Excluded Attempts (Failed / Skipped / Timed Out):")
    if not excluded:
        logger.log("  (none)")
    else:
        for item in excluded:
            logger.log(_format_excluded_line(item))

    logger.log(f"Log file: {logger.path}")
    logger.divider("=")


def _require_positive_float(
    raw_value: object,
    field_name: str,
    config_path: Path,
) -> float:
    if raw_value is None:
        raise ValueError(f"Missing required config key {field_name!r} in {config_path}.")
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        raise ValueError(f"{field_name} must be a number, got {type(raw_value).__name__}.")
    value = float(raw_value)
    if value <= 0:
        raise ValueError(f"{field_name} must be > 0, got {value}.")
    return value


def _require_positive_int(
    raw_value: object,
    field_name: str,
    config_path: Path,
) -> int:
    if raw_value is None:
        raise ValueError(f"Missing required config key {field_name!r} in {config_path}.")
    if isinstance(raw_value, bool) or not isinstance(raw_value, int):
        raise ValueError(f"{field_name} must be an integer, got {type(raw_value).__name__}.")
    if raw_value < 1:
        raise ValueError(f"{field_name} must be >= 1, got {raw_value}.")
    return raw_value


def resolve_end_game_timings(config: RunnerConfig) -> EndGameTimings:
    """Load end-game, overlay-dismiss, and exit settings from config.json with optional overrides."""
    resolved_path = config.config_path.expanduser().resolve()
    data = _load_config_json(resolved_path)

    def _pick(override: Any, key: str) -> Any:
        return override if override is not None else data.get(key)

    return EndGameTimings(
        win_wait_timeout=_require_positive_float(
            _pick(config.win_wait_timeout, "win_wait_timeout"),
            "win_wait_timeout",
            resolved_path,
        ),
        win_dismiss_timeout=_require_positive_float(
            _pick(config.win_dismiss_timeout, "win_dismiss_timeout"),
            "win_dismiss_timeout",
            resolved_path,
        ),
        level_up_dismiss_timeout=_require_positive_float(
            _pick(config.level_up_dismiss_timeout, "level_up_dismiss_timeout"),
            "level_up_dismiss_timeout",
            resolved_path,
        ),
        win_screen_close_timeout=_require_positive_float(
            _pick(config.win_screen_close_timeout, "win_screen_close_timeout"),
            "win_screen_close_timeout",
            resolved_path,
        ),
        exit_game_timeout=_require_positive_float(
            _pick(config.exit_game_timeout, "exit_game_timeout"),
            "exit_game_timeout",
            resolved_path,
        ),
        exit_game_retry_interval=_require_positive_float(
            _pick(config.exit_game_retry_interval, "exit_game_retry_interval"),
            "exit_game_retry_interval",
            resolved_path,
        ),
        exit_game_max_attempts=_require_positive_int(
            _pick(config.exit_game_max_attempts, "exit_game_max_attempts"),
            "exit_game_max_attempts",
            resolved_path,
        ),
    )


def format_duration(seconds: float) -> str:
    """Format seconds as Xs, Xm XX.Xs, or Xh XXm XX.Xs without 60.0s rounding rollover."""
    total_tenths = max(0, round(seconds * 10))
    hours, rem = divmod(total_tenths, 36000)
    minutes, tenths = divmod(rem, 600)
    secs = tenths / 10.0
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:04.1f}s"
    if minutes > 0:
        return f"{minutes}m {secs:04.1f}s"
    return f"{secs:.1f}s"


def _format_total_runtime_suffix(run_started: float | None) -> str:
    if run_started is None:
        return ""
    return f" | Total runtime: {format_duration(time.monotonic() - run_started)}"


def _normalize_group_label(raw_value: str, fallback: str) -> tuple[str, str]:
    cleaned = " ".join(raw_value.split())
    if not cleaned:
        return fallback.lower(), fallback
    return cleaned.lower(), cleaned


def _format_outcome_runtime(item: PuzzleOutcome) -> str:
    if item.status == "SKIPPED" and item.elapsed_s <= 0:
        return "not run"
    return format_duration(item.elapsed_s)


def _format_excluded_tag(item: PuzzleOutcome) -> str:
    if item.notes:
        return f"{item.status} - excluded: {item.notes}"
    return f"{item.status} - excluded"


def _format_avg_header(completed_times: list[float], excluded_count: int) -> str:
    if not completed_times:
        excl = f"; {excluded_count} excluded" if excluded_count else ""
        return f"n/a (0 completed{excl})"
    avg_s = fmean(completed_times)
    count = len(completed_times)
    game_word = "game" if count == 1 else "games"
    excl = f"; {excluded_count} excluded" if excluded_count else ""
    return f"avg {format_duration(avg_s)} ({count} {game_word}{excl})"


def _group_outcomes_for_summary(
    outcomes: list[PuzzleOutcome],
) -> tuple[dict[str, dict[str, Any]], list[PuzzleOutcome]]:
    """Group outcomes by normalized game mode, then challenge category."""
    grouped: dict[str, dict[str, Any]] = {}
    excluded: list[PuzzleOutcome] = []

    for item in outcomes:
        mode_key, mode_display = _normalize_group_label(item.game_mode, "Unknown Mode")
        type_key, type_display = _normalize_group_label(item.challenge_type, "Unknown Challenge")

        mode_bucket = grouped.setdefault(
            mode_key,
            {
                "display": mode_display,
                "completed_times": [],
                "excluded_count": 0,
                "challenges": {},
            },
        )
        type_bucket = mode_bucket["challenges"].setdefault(
            type_key,
            {
                "display": type_display,
                "completed_items": [],
                "completed_times": [],
                "excluded_items": [],
            },
        )

        if item.status == "COMPLETED":
            mode_bucket["completed_times"].append(item.elapsed_s)
            type_bucket["completed_items"].append(item)
            type_bucket["completed_times"].append(item.elapsed_s)
        else:
            mode_bucket["excluded_count"] += 1
            type_bucket["excluded_items"].append(item)
            excluded.append(item)

    return grouped, excluded


def _format_excluded_line(item: PuzzleOutcome) -> str:
    detail = item.api_command or item.goal_text
    parts = [
        f"{item.status} ({_format_outcome_runtime(item)})",
        f"{item.game_mode} {item.challenge_type}".strip(),
    ]
    if detail:
        parts.append(detail)
    if item.notes:
        parts.append(item.notes)
    return f"  {item.label}: " + " | ".join(parts)


def _format_summary_label(label: str) -> str:
    """Drop redundant ' - Challenge #N' from Daily Challenge labels; keep Event #N intact."""
    return _REDUNDANT_CHALLENGE_SUFFIX_RE.sub("", label).strip()


def _format_large_integers(text: str) -> str:
    """Add thousands separators to standalone 4+ digit integers (e.g., 35000 -> 35,000)."""
    return _LARGE_INT_RE.sub(lambda match: f"{int(match.group(1)):,}", text)


def _format_puzzle_requirement(item: PuzzleOutcome) -> str:
    """Return the formatted requirement string from api_command (falling back to goal_text)."""
    raw = " ".join((item.api_command or item.goal_text).split())
    if not raw:
        return ""
    return _format_large_integers(raw)


def _format_summary_entry_line(item: PuzzleOutcome) -> str:
    """Format one run entry under Runtimes by Game Mode and Challenge."""
    base_label = _format_summary_label(item.label)
    runtime_text = _format_outcome_runtime(item)
    requirement = _format_puzzle_requirement(item)
    req_suffix = f" | {requirement}" if requirement else ""
    if item.status == "COMPLETED":
        return f"      - {base_label}: {runtime_text}{req_suffix}"
    return f"      - {base_label}: {runtime_text}{req_suffix} [{_format_excluded_tag(item)}]"
