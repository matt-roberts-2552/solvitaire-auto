from __future__ import annotations

import json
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
WIN_OVERLAY_STATES = frozenset({ScreenState.LEVEL_UP, ScreenState.WIN_SCREEN})


@dataclass(frozen=True)
class RunnerConfig:
    dry_run: bool = False
    config_path: Path = DEFAULT_CONFIG_PATH
    exe_path: str | None = None
    win_wait_timeout: float = 12.0
    win_dismiss_timeout: float = 35.0
    score_poll_timeout: float = 2.5
    board_settle_delay: float = 0.4
    exit_game_timeout: float = 15.0
    stop_on_fail: bool = False
    win_poll_interval: float | None = None
    win_overlay_grace_sec: float | None = None
    allowed_modes: frozenset[str] | None = None
    excluded_types: frozenset[str] = frozenset()
    excluded_mode_types: frozenset[tuple[str, str]] | None = None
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


def _parse_skip_mode_types(
    raw_value: object,
    config_path: Path,
) -> frozenset[tuple[str, str]]:
    """Parse skip_mode_types mapping (e.g. {'spider': ['score']}) into normalized pairs."""
    if raw_value is None:
        return frozenset()
    if not isinstance(raw_value, dict):
        raise ValueError(
            f"skip_mode_types in {config_path} must be a JSON object mapping game mode "
            'to a list of challenge type substrings (e.g. {"spider": ["score"]}).'
        )

    pairs: set[tuple[str, str]] = set()
    for raw_mode, raw_types in raw_value.items():
        if not isinstance(raw_mode, str) or not raw_mode.strip():
            raise ValueError(
                f"Invalid game mode key {raw_mode!r} in skip_mode_types ({config_path})."
            )
        if not isinstance(raw_types, list):
            raise ValueError(
                f"skip_mode_types[{raw_mode!r}] in {config_path} must be a list of strings."
            )
        mode_norm = raw_mode.strip().lower()
        for raw_type in raw_types:
            if not isinstance(raw_type, str) or not raw_type.strip():
                raise ValueError(
                    f"Invalid challenge type entry {raw_type!r} in "
                    f"skip_mode_types[{raw_mode!r}] ({config_path})."
                )
            pairs.add((mode_norm, raw_type.strip().lower()))
    return frozenset(pairs)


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
    logger: RunLogger,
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

    logger.log("  Aborting solvitairec.exe and exiting failed puzzle...")
    client.abort()
    try:
        landed_state = ui.exit_current_game(timeout=config.exit_game_timeout)
    except SolitaireUIError as exc:
        logger.log(f"  Warning: failed to exit puzzle back to hub ({exc}).")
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

    if landed_state in WIN_OVERLAY_STATES:
        logger.log(
            f"  Detected late {landed_state.value} while exiting; dismissing win overlays..."
        )
        win_info = ui.dismiss_win_and_level_up(timeout=config.win_dismiss_timeout)
        elapsed = time.monotonic() - started
        points = win_info.stats.get("Points Earned", "n/a")
        logger.log(
            f"  Completed (late win) in {elapsed:.1f}s | level={win_info.level_number} | "
            f"points={points}"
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

    logger.log(f"  Exited failed puzzle to {landed_state.value}; continuing run.")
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
    if outcome.status != "FAILED_TO_WIN":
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
) -> PuzzleOutcome:
    """Parse popup_0, optionally dry-run, play board, monitor Solvitaire, and clear win modals."""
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
    poll_interval, overlay_grace_sec = _resolve_monitor_timings(config)
    _ensure_client_running(client, logger)

    ui.click_objective_play()
    if config.board_settle_delay > 0:
        time.sleep(config.board_settle_delay)

    start_score = read_start_score(ui, parsed, config, logger)
    api_cmd = parsed.to_api_command(start_score=start_score)
    logger.log(f"  Sending to Solvitaire: {api_cmd}")

    parsed.apply_to_client(client, start_score=start_score)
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
            f"  solve() aborted after {monitor.elapsed_s:.1f}s on persistent "
            f"{monitor.aborted_on_overlay.value} | "
            f"solve={_summarize_raw_output(monitor.solve_res.raw)!r}"
        )
        completion_note = f"aborted_on_{monitor.aborted_on_overlay.value.lower()}"
    else:
        logger.log(
            f"  wait() returned after {monitor.elapsed_s:.1f}s | "
            f"solve={_summarize_raw_output(monitor.solve_res.raw)!r} | "
            f"wait={_summarize_raw_output(monitor.wait_res.raw)!r} | "
            f"status={monitor.final_status.status.value} "
            f"(pause_mode={monitor.final_status.pause_mode})"
        )
        overlay = wait_for_win_overlay(ui, config.win_wait_timeout)
        if overlay is None:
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
                logger=logger,
            )

    logger.log(
        f"  Dismissing win/level-up overlays (timeout={config.win_dismiss_timeout:.1f}s "
        "for animations and buttons)..."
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
    logger.log(f"Run finished in {total_elapsed_s:.1f}s | {len(outcomes)} puzzle(s) | {summary}")
    for item in outcomes:
        note = f" | {item.notes}" if item.notes else ""
        logger.log(
            f"  {item.label}: {item.status} ({item.elapsed_s:.1f}s) | "
            f"{item.game_mode} {item.challenge_type} | {item.api_command or item.goal_text}{note}"
        )
    logger.log(f"Log file: {logger.path}")
    logger.divider("=")
