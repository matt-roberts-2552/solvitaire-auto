from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from solvitaire_client import (
    DEFAULT_CONFIG_PATH,
    CommandResult,
    SolvitaireClient,
    SolvitaireError,
    load_config,
)


class StreamPrinter:
    """Toggleable live stdout printer for long-running Solvitaire commands."""

    def __init__(self) -> None:
        self.enabled = False

    def __call__(self, text: str) -> None:
        if self.enabled:
            sys.stdout.write(text)
            sys.stdout.flush()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Probe Solvitaire v5.2.0 challenge commands via solvitaire_client.py."
    )
    parser.add_argument(
        "--play",
        action="store_true",
        help="Also run 'challenge play' against an open Microsoft Solitaire board.",
    )
    parser.add_argument(
        "--challenge-num",
        type=int,
        default=1,
        help="Challenge number passed to 'challenge create/play' (default: 1).",
    )
    parser.add_argument(
        "--boards",
        type=int,
        default=1,
        help="Board count passed to 'challenge boards' (default: 1).",
    )
    parser.add_argument(
        "--play-timeout",
        type=float,
        default=180.0,
        help="Timeout in seconds for 'challenge play' (default: 180).",
    )
    parser.add_argument(
        "--countdown",
        type=int,
        default=3,
        help="Seconds to wait after Enter before starting playback (default: 3).",
    )
    return parser.parse_args()


def _snapshot_files(directory: Path) -> dict[Path, int]:
    directory.mkdir(parents=True, exist_ok=True)
    return {
        path.relative_to(directory): path.stat().st_size
        for path in directory.rglob("*")
        if path.is_file()
    }


def _print_result(title: str, result: CommandResult) -> None:
    print(f"\n=== {title} ({result.elapsed_sec:.2f}s) ===")
    print(f"Command: {result.command}")
    print(result.raw if result.raw else "<empty>")


def _print_status(title: str, client: SolvitaireClient) -> None:
    st = client.status()
    print(f"\n=== {title} ({st.elapsed_sec:.2f}s) ===")
    print(f"Parsed: {st.status.value}")
    print(f"Raw:    {st.raw!r}")


def _report_file_changes(
    label: str,
    before: dict[Path, int],
    after: dict[Path, int],
) -> None:
    added = sorted(set(after) - set(before))
    modified = sorted(
        path for path in (set(after) & set(before)) if after[path] != before[path]
    )
    print(f"\n=== Results folder changes ({label}) ===")
    if not added and not modified:
        print("No files created or resized.")
        return
    for path in added:
        print(f"[NEW]      {path} ({after[path]} bytes)")
    for path in modified:
        print(f"[MODIFIED] {path} ({before[path]} -> {after[path]} bytes)")


def _run_setup_probe(
    client: SolvitaireClient,
    results_dir: Path,
    challenge_num: int,
    boards: int,
) -> dict[Path, int]:
    before = _snapshot_files(results_dir)
    _print_result("tracelevel 5", client.set_trace_level(5))
    _print_result("mode msft", client.mode_msft())
    _print_status("status (after mode msft)", client)
    _print_result(
        "challenge create",
        client.challenge_create(challenge_num, results_dir),
    )
    _print_result(
        "challenge boards",
        client.challenge_boards(boards),
    )
    after = _snapshot_files(results_dir)
    _report_file_changes("after setup", before, after)
    return after


def _wait_countdown(seconds: int) -> None:
    for remaining in range(seconds, 0, -1):
        print(f"Starting playback in {remaining}...", flush=True)
        time.sleep(1.0)


def _run_play_probe(
    client: SolvitaireClient,
    streamer: StreamPrinter,
    results_dir: Path,
    challenge_num: int,
    before_play: dict[Path, int],
    timeout_sec: float,
    countdown: int,
) -> None:
    print(
        "\nOpen a simple 1-board Daily Challenge in Microsoft Solitaire Collection "
        "until cards are dealt.\nMove this cmd window off the game board before continuing."
    )
    input("Press Enter when the board is visible and ready...")
    _wait_countdown(max(countdown, 0))

    print("\n=== challenge play (live stream) ===")
    streamer.enabled = True
    try:
        result = client.challenge_play(challenge_num, results_dir, timeout=timeout_sec)
    finally:
        streamer.enabled = False
        print()

    _print_result("challenge play summary", result)
    _print_status("status (immediately after challenge play)", client)
    after_play = _snapshot_files(results_dir)
    _report_file_changes("after play", before_play, after_play)


def main() -> None:
    args = _parse_args()
    streamer = StreamPrinter()

    try:
        config = load_config(DEFAULT_CONFIG_PATH)
        print(f"Config:      {DEFAULT_CONFIG_PATH}")
        print(f"Executable:  {config.solvitaire_exe_path}")
        print(f"Results dir: {config.results_dir}")

        with SolvitaireClient.from_config(config, on_chunk=streamer) as client:
            print("\n=== Startup Banner ===")
            print(client.startup_banner)

            after_setup = _run_setup_probe(
                client,
                config.results_dir,
                args.challenge_num,
                args.boards,
            )
            if args.play:
                _run_play_probe(
                    client,
                    streamer,
                    config.results_dir,
                    args.challenge_num,
                    after_setup,
                    args.play_timeout,
                    args.countdown,
                )
    except KeyboardInterrupt:
        print("\nInterrupted by user; exiting cleanly.")
    except (SolvitaireError, FileNotFoundError, ValueError) as exc:
        print(f"\nError: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
