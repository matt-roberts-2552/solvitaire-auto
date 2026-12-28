from __future__ import annotations

import argparse
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TextIO

from solvitaire_client import (
    DEFAULT_CONFIG_PATH,
    CommandResult,
    SolvitaireClient,
    SolvitaireError,
    load_config,
)


class TimestampedLogger:
    """Thread-safe line-buffered logger writing to stdout and a log file."""

    def __init__(self, log_file: TextIO) -> None:
        self._log_file = log_file
        self._lock = threading.Lock()
        self._partial = ""
        self.stream_enabled = False

    def _timestamp(self) -> str:
        return datetime.now().strftime("%H:%M:%S.%f")[:-3]

    def write_line(self, message: str) -> None:
        stamped = f"[{self._timestamp()}] {message}"
        with self._lock:
            print(stamped, flush=True)
            self._log_file.write(f"{stamped}\n")
            self._log_file.flush()

    def on_chunk(self, text: str) -> None:
        with self._lock:
            if not self.stream_enabled:
                return
            normalized = text.replace("\r\n", "\n").replace("\r", "\n")
            self._partial += normalized
            while "\n" in self._partial:
                line, self._partial = self._partial.split("\n", 1)
                stamped = f"[{self._timestamp()}] | {line}"
                print(stamped, flush=True)
                self._log_file.write(f"{stamped}\n")
            self._log_file.flush()

    def flush_partial(self) -> None:
        with self._lock:
            if self._partial:
                stamped = f"[{self._timestamp()}] | {self._partial}"
                print(stamped, flush=True)
                self._log_file.write(f"{stamped}\n")
                self._log_file.flush()
                self._partial = ""


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Test Solvitaire v5.2.0 solve/wait/status flow over stdin without moving the mouse."
    )
    parser.add_argument(
        "--challenge-num",
        type=int,
        default=1,
        help="Challenge number for challenge create/play (default: 1).",
    )
    parser.add_argument(
        "--boards",
        type=int,
        default=1,
        help="Board count for challenge boards (default: 1).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=240.0,
        help="Timeout in seconds for solve/wait/play (default: 240).",
    )
    parser.add_argument(
        "--countdown",
        type=int,
        default=5,
        help="Seconds after Enter to release the mouse before starting (default: 5).",
    )
    parser.add_argument(
        "--no-challenge",
        action="store_true",
        help="Skip challenge create/boards and run bare mode msft + solve.",
    )
    parser.add_argument(
        "--unquoted-path",
        action="store_true",
        help="Send results_dir without double quotes to test path parsing.",
    )
    parser.add_argument(
        "--skip-wait",
        action="store_true",
        help="Skip sending 'wait' after 'solve'.",
    )
    parser.add_argument(
        "--poll-status",
        type=float,
        default=0.0,
        help="If more than 0, poll 'status' every N seconds instead of calling 'wait'.",
    )
    parser.add_argument(
        "--test-play",
        action="store_true",
        help="Try 'challenge play' after solve/wait finishes.",
    )
    return parser.parse_args()


def _create_log_path(base_dir: Path) -> Path:
    logs_dir = base_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return logs_dir / f"solve_probe_{stamp}.log"


def _snapshot_files(directory: Path) -> dict[Path, int]:
    directory.mkdir(parents=True, exist_ok=True)
    return {
        path.relative_to(directory): path.stat().st_size
        for path in directory.rglob("*")
        if path.is_file()
    }


def _report_file_changes(
    logger: TimestampedLogger,
    label: str,
    before: dict[Path, int],
    after: dict[Path, int],
) -> None:
    added = sorted(set(after) - set(before))
    modified = sorted(
        path for path in (set(after) & set(before)) if after[path] != before[path]
    )
    logger.write_line(f"=== Results folder changes ({label}) ===")
    if not added and not modified:
        logger.write_line("No files created or resized.")
        return
    for path in added:
        logger.write_line(f"[NEW]      {path} ({after[path]} bytes)")
    for path in modified:
        logger.write_line(f"[MODIFIED] {path} ({before[path]} -> {after[path]} bytes)")


def _log_result(logger: TimestampedLogger, label: str, result: CommandResult) -> None:
    logger.flush_partial()
    body = result.raw if result.raw else "<empty>"
    logger.write_line(f"=== {label} ({result.elapsed_sec:.2f}s) | cmd={result.command!r} ===")
    for line in body.splitlines():
        logger.write_line(f"  {line}")


def _log_status(logger: TimestampedLogger, label: str, client: SolvitaireClient) -> str:
    st = client.status()
    logger.flush_partial()
    logger.write_line(
        f"=== {label} ({st.elapsed_sec:.2f}s) | parsed={st.status.value} | raw={st.raw!r} ==="
    )
    return st.raw


def _wait_countdown(logger: TimestampedLogger, seconds: int) -> None:
    for remaining in range(max(seconds, 0), 0, -1):
        logger.write_line(f"Hands off mouse/keyboard - starting in {remaining}...")
        time.sleep(1.0)


def _configure_challenge(
    client: SolvitaireClient,
    logger: TimestampedLogger,
    results_dir: Path,
    args: argparse.Namespace,
) -> None:
    if args.no_challenge:
        logger.write_line("Skipping challenge create/boards (--no-challenge).")
        return

    if args.unquoted_path:
        create_cmd = f"challenge create {args.challenge_num} {results_dir.resolve()}"
        create_res = client.send_raw(create_cmd)
    else:
        create_res = client.challenge_create(args.challenge_num, results_dir)

    _log_result(logger, "challenge create", create_res)
    _log_result(logger, "challenge boards", client.challenge_boards(args.boards))


def _poll_until_settled(
    client: SolvitaireClient,
    logger: TimestampedLogger,
    interval_sec: float,
    timeout_sec: float,
) -> None:
    deadline = time.monotonic() + timeout_sec
    last_raw: str | None = None
    while time.monotonic() < deadline:
        raw = _log_status(logger, "status (poll)", client)
        normalized = raw.strip().upper()
        if normalized in {"SOLVED", "DEALT", "EXPOSE", "CHOOSEFROM", "CONFIRMCARD"}:
            logger.write_line(f"Polling stopped on status={raw!r}.")
            return
        if "UNEXPECTED PAUSE" in normalized:
            logger.write_line(f"Polling stopped due to pause: {raw!r}.")
            return
        if last_raw is not None and raw != last_raw:
            logger.write_line(f"Status changed: {last_raw!r} -> {raw!r}")
        last_raw = raw
        time.sleep(interval_sec)
    logger.write_line(f"Polling reached timeout ({timeout_sec:.1f}s).")


def _run_solve_and_wait(
    client: SolvitaireClient,
    logger: TimestampedLogger,
    args: argparse.Namespace,
) -> None:
    logger.stream_enabled = True
    try:
        solve_res = client.send_raw("solve", timeout=args.timeout)
        _log_result(logger, "solve", solve_res)

        if args.poll_status > 0:
            _poll_until_settled(client, logger, args.poll_status, args.timeout)
        elif not args.skip_wait:
            wait_res = client.wait(timeout=args.timeout)
            _log_result(logger, "wait", wait_res)

        _log_status(logger, "status (after solve/wait)", client)
    finally:
        logger.flush_partial()
        logger.stream_enabled = False


def _maybe_test_replay(
    client: SolvitaireClient,
    logger: TimestampedLogger,
    results_dir: Path,
    args: argparse.Namespace,
) -> None:
    if not args.test_play or args.no_challenge:
        return
    logger.stream_enabled = True
    try:
        if args.unquoted_path:
            play_cmd = f"challenge play {args.challenge_num} {results_dir.resolve()}"
            play_res = client.send_raw(play_cmd, timeout=args.timeout)
        else:
            play_res = client.challenge_play(
                args.challenge_num,
                results_dir,
                timeout=args.timeout,
            )
        _log_result(logger, "challenge play", play_res)
        _log_status(logger, "status (after challenge play)", client)
    finally:
        logger.flush_partial()
        logger.stream_enabled = False


def main() -> None:
    args = _parse_args()
    base_dir = Path(__file__).resolve().parent
    log_path = _create_log_path(base_dir)

    with log_path.open("w", encoding="utf-8") as log_file:
        logger = TimestampedLogger(log_file)
        logger.write_line(f"Log file: {log_path}")

        try:
            config = load_config(DEFAULT_CONFIG_PATH)
            logger.write_line(f"Config:      {DEFAULT_CONFIG_PATH}")
            logger.write_line(f"Executable:  {config.solvitaire_exe_path}")
            logger.write_line(f"Results dir: {config.results_dir}")

            before = _snapshot_files(config.results_dir)
            with SolvitaireClient.from_config(config, on_chunk=logger.on_chunk) as client:
                logger.write_line(f"Startup banner: {client.startup_banner}")
                _log_result(logger, "tracelevel 9", client.set_trace_level(9))
                _log_result(logger, "mode msft", client.mode_msft())
                _log_status(logger, "status (after mode msft)", client)

                _configure_challenge(client, logger, config.results_dir, args)
                _log_status(logger, "status (before solve)", client)

                print(
                    "\nOpen a simple 1-board Daily Challenge in Microsoft Solitaire Collection "
                    "until cards are dealt.\nMove this cmd window off the game board before continuing."
                )
                input("Press Enter when ready, then release the mouse and keyboard...")
                _wait_countdown(logger, args.countdown)

                _run_solve_and_wait(client, logger, args)
                after_solve = _snapshot_files(config.results_dir)
                _report_file_changes(logger, "after solve/wait", before, after_solve)

                _maybe_test_replay(client, logger, config.results_dir, args)
                if args.test_play and not args.no_challenge:
                    after_play = _snapshot_files(config.results_dir)
                    _report_file_changes(logger, "after challenge play", after_solve, after_play)

                logger.write_line("=== DONE ===")
        except KeyboardInterrupt:
            logger.write_line("Interrupted by user.")
        except (SolvitaireError, FileNotFoundError, ValueError) as exc:
            logger.write_line(f"Error: {exc}")
            sys.exit(1)


if __name__ == "__main__":
    main()
    