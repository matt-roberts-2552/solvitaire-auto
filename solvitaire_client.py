from __future__ import annotations

import codecs
import csv
import io
import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

PROMPT_PATTERN = re.compile(r"(?:^|\r?\n)API:[ \t]*(?:\r?\n)?$")
STATUS_PATTERN = re.compile(
    r"\b(STARTSOLVE|SOLVING|DEALT|SOLVED|EXPOSE|CHOOSEFROM|CONFIRMCARD)\b",
    re.IGNORECASE,
)
PAUSE_PATTERN = re.compile(
    r"\bunexpected\s+pause(?:\s+mode\s+(\d+))?\b",
    re.IGNORECASE,
)

ALLOWED_SUITS = frozenset({"s", "h", "d", "c"})
ALLOWED_DIFFICULTIES = frozenset({"easy", "moderate", "hard", "seed"})
ALLOWED_LINE_ENDINGS = frozenset({"\n", "\r\n"})
ALLOWED_KEYS = frozenset(
    {
        "up",
        "down",
        "left",
        "right",
        "backspace",
        "enter",
        "space",
        "escape",
        "tab",
        "f7",
    }
)
GAME_VARIANTS: dict[str, frozenset[int]] = {
    "klondike": frozenset({1, 3}),
    "spider": frozenset({1, 2, 4}),
    "freecell": frozenset(),
    "pyramid": frozenset(),
    "tripeaks": frozenset(),
}


class SolvitaireError(RuntimeError):
    """Base error raised for Solvitaire CLI failures."""


class SolvitaireTimeoutError(SolvitaireError):
    """Raised when solvitairec.exe does not return a prompt in time."""


class SolvitaireProcessError(SolvitaireError):
    """Raised when solvitairec.exe exits unexpectedly or throws an exception."""


class SolvitaireStatus(str, Enum):
    STARTSOLVE = "STARTSOLVE"
    SOLVING = "SOLVING"
    DEALT = "DEALT"
    SOLVED = "SOLVED"
    EXPOSE = "EXPOSE"
    CHOOSEFROM = "CHOOSEFROM"
    CONFIRMCARD = "CONFIRMCARD"
    UNEXPECTED_PAUSE = "UNEXPECTED_PAUSE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class SolvitaireConfig:
    solvitaire_exe_path: Path
    working_dir: Path | None
    results_dir: Path
    startup_timeout: float = 30.0
    command_timeout: float = 30.0
    wait_timeout: float = 3600.0
    line_ending: str = "\n"
    trace_level: int = 5


@dataclass(frozen=True)
class CommandResult:
    command: str
    raw: str
    elapsed_sec: float


@dataclass(frozen=True)
class StatusResult:
    status: SolvitaireStatus
    raw: str
    elapsed_sec: float
    pause_mode: int | None = None

    @property
    def is_ready_to_solve(self) -> bool:
        return self.status == SolvitaireStatus.STARTSOLVE

    @property
    def is_solving(self) -> bool:
        return self.status == SolvitaireStatus.SOLVING

    @property
    def is_paused(self) -> bool:
        return self.status == SolvitaireStatus.UNEXPECTED_PAUSE


def _load_json_object(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Config file not found at {config_path}. Create config.json before running."
        )
    try:
        # utf-8-sig handles optional UTF-8 BOMs saved by Windows editors like Notepad.
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Invalid JSON in {config_path} (line {exc.lineno}, column {exc.colno}): "
            f"{exc.msg}. Escape Windows backslashes as \\\\ or use forward slashes /."
        ) from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Expected a top-level JSON object in {config_path}, got {type(data).__name__}."
        )
    return data


def _resolve_config_path(raw_value: object, field_name: str, base_dir: Path) -> Path:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError(f"{field_name} must be a non-empty path string.")
    candidate = Path(raw_value.strip()).expanduser()
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return candidate.resolve()


def _resolve_optional_path(
    raw_value: object,
    field_name: str,
    base_dir: Path,
) -> Path | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, str) and not raw_value.strip():
        return None
    return _resolve_config_path(raw_value, field_name, base_dir)


def _parse_positive_float(raw_value: object, field_name: str, default: float) -> float:
    if raw_value is None:
        return default
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        raise ValueError(f"{field_name} must be a number, got {type(raw_value).__name__}.")
    value = float(raw_value)
    if value <= 0:
        raise ValueError(f"{field_name} must be greater than 0, got {value}.")
    return value


def _parse_line_ending(raw_value: object) -> str:
    if raw_value is None:
        return "\n"
    if not isinstance(raw_value, str) or raw_value not in ALLOWED_LINE_ENDINGS:
        raise ValueError(f"line_ending must be '\\n' or '\\r\\n', got {raw_value!r}.")
    return raw_value


def _parse_trace_level(raw_value: object, default: int = 5) -> int:
    if raw_value is None:
        return default
    if isinstance(raw_value, bool) or not isinstance(raw_value, int):
        raise ValueError(f"trace_level must be an integer, got {type(raw_value).__name__}.")
    return _validate_int(raw_value, "trace_level", 1, 9)


def load_config(config_path: str | Path = DEFAULT_CONFIG_PATH) -> SolvitaireConfig:
    """Load and validate Solvitaire paths and runtime settings from JSON."""
    resolved_config_path = Path(config_path).expanduser().resolve()
    base_dir = resolved_config_path.parent
    data = _load_json_object(resolved_config_path)

    exe_path = _resolve_config_path(
        data.get("solvitaire_exe_path"),
        "solvitaire_exe_path",
        base_dir,
    )
    working_dir = _resolve_optional_path(data.get("working_dir"), "working_dir", base_dir)
    results_dir = _resolve_optional_path(data.get("results_dir"), "results_dir", base_dir)
    if results_dir is None:
        results_dir = (base_dir / "results").resolve()

    return SolvitaireConfig(
        solvitaire_exe_path=exe_path,
        working_dir=working_dir,
        results_dir=results_dir,
        startup_timeout=_parse_positive_float(
            data.get("startup_timeout"),
            "startup_timeout",
            30.0,
        ),
        command_timeout=_parse_positive_float(
            data.get("command_timeout"),
            "command_timeout",
            30.0,
        ),
        wait_timeout=_parse_positive_float(
            data.get("wait_timeout"),
            "wait_timeout",
            3600.0,
        ),
        line_ending=_parse_line_ending(data.get("line_ending")),
        trace_level=_parse_trace_level(data.get("trace_level"), 5),
    )


def _validate_int(value: int, name: str, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}.")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}.")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}.")
    return value


def _validate_card_rank(card: int) -> int:
    return _validate_int(card, "card", 1, 13)


def _validate_suit(suit: str) -> str:
    normalized = suit.strip().lower()
    if normalized not in ALLOWED_SUITS:
        raise ValueError(f"suit must be one of {sorted(ALLOWED_SUITS)}, got {suit!r}.")
    return normalized


def _validate_moves(moves: int | None) -> int | None:
    if moves is None:
        return None
    return _validate_int(moves, "moves", 1)


def _reject_control_chars(text: str, name: str) -> str:
    if "\n" in text or "\r" in text:
        raise ValueError(f"{name} must not contain newline characters.")
    return text


def _format_quoted_path(path: str | Path) -> str:
    resolved = str(Path(path).expanduser().resolve())
    if '"' in resolved:
        raise ValueError(f"Path must not contain double quotes: {resolved!r}")
    return f'"{resolved}"'


def _format_arg_path(path: str | Path) -> str:
    resolved = str(Path(path).expanduser().resolve())
    if '"' in resolved:
        raise ValueError(f"Path must not contain double quotes: {resolved!r}")
    if any(ch.isspace() for ch in resolved):
        return f'"{resolved}"'
    return resolved


def _strip_prompt(text: str) -> str:
    return PROMPT_PATTERN.sub("", text).strip()


def _parse_status_result(raw: str) -> tuple[SolvitaireStatus, int | None]:
    pause_match = PAUSE_PATTERN.search(raw)
    if pause_match:
        mode = int(pause_match.group(1)) if pause_match.group(1) is not None else None
        return SolvitaireStatus.UNEXPECTED_PAUSE, mode

    status_match = STATUS_PATTERN.search(raw)
    if not status_match:
        return SolvitaireStatus.UNKNOWN, None
    return SolvitaireStatus(status_match.group(1).upper()), None


def _build_version_command(game: str, variant: int | None) -> str:
    normalized = game.strip().lower()
    if normalized not in GAME_VARIANTS:
        raise ValueError(f"Unsupported game {game!r}. Choose from {sorted(GAME_VARIANTS)}.")
    allowed_variants = GAME_VARIANTS[normalized]
    if allowed_variants:
        if variant is None or variant not in allowed_variants:
            raise ValueError(
                f"{normalized} requires variant in {sorted(allowed_variants)}, got {variant!r}."
            )
        return f"version {normalized} {variant}"
    if variant is not None:
        raise ValueError(f"{normalized} does not accept a variant, got {variant!r}.")
    return f"version {normalized}"


def _build_difficulty_command(difficulty: str, seed: int | None) -> str:
    normalized = difficulty.strip().lower()
    if normalized not in ALLOWED_DIFFICULTIES:
        raise ValueError(
            f"Unsupported difficulty {difficulty!r}. Choose from {sorted(ALLOWED_DIFFICULTIES)}."
        )
    if normalized == "seed":
        if seed is None:
            raise ValueError("difficulty='seed' requires a non-negative integer seed.")
        return f"difficulty seed {_validate_int(seed, 'seed', 0)}"
    if seed is not None:
        raise ValueError(f"seed is only valid when difficulty='seed', got {seed!r}.")
    return f"difficulty {normalized}"


def _build_keystroke_command(
    key: str,
    *,
    control: bool = False,
    alt: bool = False,
    shift: bool = False,
) -> str:
    normalized = key.strip().lower()
    if normalized not in ALLOWED_KEYS:
        raise ValueError(f"Unsupported key {key!r}. Choose from {sorted(ALLOWED_KEYS)}.")
    parts = ["keystroke"]
    if control:
        parts.append("control")
    if alt:
        parts.append("alt")
    if shift:
        parts.append("shift")
    parts.append(normalized)
    return " ".join(parts)


def _close_stdin(proc: subprocess.Popen[bytes]) -> None:
    if proc.stdin is not None and not proc.stdin.closed:
        try:
            proc.stdin.close()
        except OSError:
            pass


def _list_pids_by_image(image_name: str) -> set[int]:
    """Return active PIDs matching image_name via Windows tasklist."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5.0,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set()

    if completed.returncode != 0:
        return set()

    pids: set[int] = set()
    target = image_name.lower()
    for row in csv.reader(io.StringIO(completed.stdout)):
        if len(row) >= 2 and row[0].strip().lower() == target and row[1].strip().isdigit():
            pids.add(int(row[1].strip()))
    return pids


def _taskkill_tree(pid: int) -> tuple[bool, str]:
    """Force-terminate a Windows process and all of its descendants."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5.0,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)

    detail = " ".join(
        part.strip() for part in (completed.stdout, completed.stderr) if part.strip()
    )
    if completed.returncode == 0:
        return True, detail or "terminated"
    # Exit code 128 indicates the PID had already exited before taskkill ran.
    if completed.returncode == 128 or "not found" in detail.lower():
        return True, detail or "already exited"
    return False, f"exit {completed.returncode}: {detail}"


def _wait_for_image_extras_exit(
    image_name: str,
    pre_start_pids: set[int],
    *,
    timeout: float,
) -> set[int]:
    """Poll until no newly spawned processes matching image_name remain."""
    deadline = time.monotonic() + timeout
    remaining = _list_pids_by_image(image_name) - pre_start_pids
    while remaining and time.monotonic() < deadline:
        time.sleep(0.1)
        remaining = _list_pids_by_image(image_name) - pre_start_pids
    return remaining


def _kill_process_and_extras(
    proc: subprocess.Popen[bytes],
    image_name: str,
    pre_start_pids: set[int],
    *,
    timeout: float = 3.0,
) -> tuple[bool, str]:
    """Terminate proc's tree plus any newly spawned PIDs matching image_name."""
    messages: list[str] = []
    if proc.poll() is None:
        ok, detail = _taskkill_tree(proc.pid)
        messages.append(f"pid {proc.pid}: {detail}")
        if not ok:
            try:
                proc.kill()
            except OSError as exc:
                messages.append(f"proc.kill() failed: {exc}")

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        messages.append(f"pid {proc.pid} still alive after {timeout:.1f}s")

    extra_pids = _list_pids_by_image(image_name) - pre_start_pids
    for extra_pid in sorted(extra_pids):
        _, detail = _taskkill_tree(extra_pid)
        messages.append(f"extra pid {extra_pid}: {detail}")

    remaining_extra = _wait_for_image_extras_exit(image_name, pre_start_pids, timeout=2.0)
    still_running = proc.poll() is None or bool(remaining_extra)
    if remaining_extra:
        messages.append(f"still running {image_name} PID(s): {sorted(remaining_extra)}")
    return (not still_running), "; ".join(messages)


class SolvitaireClient:
    """Thin stdin/stdout wrapper around Solvitaire v5.2.0 solvitairec.exe."""

    def __init__(
        self,
        exe_path: str | Path,
        working_dir: str | Path | None = None,
        *,
        startup_timeout: float = 30.0,
        command_timeout: float = 30.0,
        wait_timeout: float = 3600.0,
        line_ending: str = "\n",
        trace_level: int = 5,
        on_chunk: Callable[[str], None] | None = None,
    ) -> None:
        self.exe_path = Path(exe_path).expanduser().resolve()
        self.working_dir = (
            Path(working_dir).expanduser().resolve()
            if working_dir is not None
            else self.exe_path.parent
        )
        self.startup_timeout = startup_timeout
        self.command_timeout = command_timeout
        self.wait_timeout = wait_timeout
        self.line_ending = line_ending
        self.trace_level = _validate_int(trace_level, "trace_level", 1, 9)
        self.on_chunk = on_chunk

        self.startup_banner = ""
        self._proc: subprocess.Popen[bytes] | None = None
        self._pre_start_pids: set[int] = set()
        self._reader_thread: threading.Thread | None = None
        self._cond = threading.Condition()
        self._buffer = ""
        self._eof = False

    @classmethod
    def from_config(
        cls,
        config: SolvitaireConfig,
        *,
        on_chunk: Callable[[str], None] | None = None,
    ) -> SolvitaireClient:
        """Construct a client directly from a loaded SolvitaireConfig."""
        return cls(
            exe_path=config.solvitaire_exe_path,
            working_dir=config.working_dir,
            startup_timeout=config.startup_timeout,
            command_timeout=config.command_timeout,
            wait_timeout=config.wait_timeout,
            line_ending=config.line_ending,
            trace_level=config.trace_level,
            on_chunk=on_chunk,
        )

    def __enter__(self) -> SolvitaireClient:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> str:
        if self.is_running:
            return self.startup_banner
        if not self.exe_path.is_file():
            raise FileNotFoundError(
                f"solvitairec.exe not found at {self.exe_path}. "
                f"Update solvitaire_exe_path in config.json."
            )

        existing_pids = _list_pids_by_image(self.exe_path.name)
        if existing_pids:
            pid_list = ", ".join(str(pid) for pid in sorted(existing_pids))
            raise SolvitaireProcessError(
                f"{self.exe_path.name} is already running (PID(s): {pid_list}). "
                "Close the existing instance before starting a new one."
            )

        with self._cond:
            self._buffer = ""
            self._eof = False

        self._pre_start_pids = existing_pids
        self._proc = subprocess.Popen(
            [str(self.exe_path)],
            cwd=str(self.working_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            text=False,
        )
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="solvitaire-stdout-reader",
            daemon=True,
        )
        self._reader_thread.start()

        banner, _ = self._wait_for_prompt(self.startup_timeout, context="startup")
        self.startup_banner = banner
        return banner

    def _shutdown_process(self, *, graceful_stdin_wait: float) -> None:
        proc = self._proc
        if proc is None:
            return

        if graceful_stdin_wait > 0:
            _close_stdin(proc)
            if proc.poll() is None:
                try:
                    proc.wait(timeout=graceful_stdin_wait)
                except subprocess.TimeoutExpired:
                    pass

        stopped, detail = _kill_process_and_extras(
            proc,
            self.exe_path.name,
            self._pre_start_pids,
        )
        _close_stdin(proc)

        if not stopped:
            raise SolvitaireProcessError(
                f"Failed to stop {self.exe_path.name} completely ({detail}). "
                "Refusing to launch a second instance."
            )

        self._proc = None
        self._pre_start_pids = set()
        with self._cond:
            self._eof = True
            self._cond.notify_all()

        if self._reader_thread is not None:
            self._reader_thread.join(timeout=1.0)
            self._reader_thread = None

    def close(self) -> None:
        """Close stdin and shut down solvitairec.exe's process tree gracefully, escalating if needed."""
        self._shutdown_process(graceful_stdin_wait=3.0)

    def abort(self) -> None:
        """Immediately force-kill solvitairec.exe's process tree (used to break a stuck loop)."""
        self._shutdown_process(graceful_stdin_wait=0.0)

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return

        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while True:
                chunk = proc.stdout.read(1024)
                if not chunk:
                    tail = decoder.decode(b"", final=True)
                    if tail:
                        self._append_output(tail)
                    break
                text = decoder.decode(chunk, final=False)
                if text:
                    self._append_output(text)
        except OSError:
            pass
        finally:
            with self._cond:
                self._eof = True
                self._cond.notify_all()

    def _append_output(self, text: str) -> None:
        with self._cond:
            self._buffer += text
            self._cond.notify_all()
        if self.on_chunk is not None:
            self.on_chunk(text)

    def _ensure_running(self) -> subprocess.Popen[bytes]:
        if self._proc is None or self._proc.poll() is not None or self._proc.stdin is None:
            code = self._proc.poll() if self._proc is not None else None
            raise SolvitaireProcessError(
                f"solvitairec.exe is not running (exit code: {code}). Call start() first."
            )
        return self._proc

    def _wait_for_prompt(self, timeout: float, *, context: str) -> tuple[str, float]:
        start_time = time.monotonic()
        deadline = start_time + timeout

        with self._cond:
            while True:
                if PROMPT_PATTERN.search(self._buffer):
                    raw_all = self._buffer
                    self._buffer = ""
                    break

                if self._eof:
                    raw_all = self._buffer
                    self._buffer = ""
                    code = self._proc.poll() if self._proc is not None else None
                    raise SolvitaireProcessError(
                        f"solvitairec.exe exited unexpectedly during {context} "
                        f"(exit code: {code}). Output:\n{raw_all.strip()}"
                    )

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    partial = self._buffer
                    raise SolvitaireTimeoutError(
                        f"Timed out after {timeout:.1f}s waiting for API prompt during "
                        f"{context}. Partial output:\n{partial.strip()}"
                    )
                self._cond.wait(timeout=remaining)

        cleaned = _strip_prompt(raw_all)
        if "Exception in thread" in cleaned:
            raise SolvitaireProcessError(
                f"solvitairec.exe reported a Java exception during {context}:\n{cleaned}"
            )
        return cleaned, time.monotonic() - start_time

    def send_raw(self, command: str, *, timeout: float | None = None) -> CommandResult:
        _reject_control_chars(command, "command")
        proc = self._ensure_running()
        assert proc.stdin is not None

        with self._cond:
            # Clear any unsolicited output accumulated between commands.
            self._buffer = ""

        payload = f"{command}{self.line_ending}".encode("utf-8")
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except OSError as exc:
            raise SolvitaireProcessError(
                f"Failed writing command {command!r} to solvitairec.exe."
            ) from exc

        effective_timeout = self.command_timeout if timeout is None else timeout
        raw, elapsed = self._wait_for_prompt(effective_timeout, context=command or "<blank>")
        return CommandResult(command=command, raw=raw, elapsed_sec=elapsed)

    # --- General & Mode Commands ---

    def reset(self) -> CommandResult:
        """Reset current state of Solvitaire."""
        return self.send_raw("reset")

    def mode_msft(self) -> CommandResult:
        """Switch to Microsoft Solitaire Collection mode."""
        return self.send_raw("mode msft")

    def mode_play(self) -> CommandResult:
        """Switch to Play Game mode."""
        return self.send_raw("mode play")

    def set_trace_level(self, level: int) -> CommandResult:
        """Set logging verbosity (1-9)."""
        return self.send_raw(f"tracelevel {_validate_int(level, 'level', 1, 9)}")

    def setup_msft_mode(self, *, trace_level: int | None = None) -> StatusResult:
        """Set trace level, enter Microsoft Solitaire mode, and return initial status."""
        effective_level = self.trace_level if trace_level is None else trace_level
        self.set_trace_level(effective_level)
        self.mode_msft()
        return self.status()

    # --- Microsoft Solitaire Collection Challenge Commands ---

    def challenge_create(self, challenge_num: int, results_dir: str | Path) -> CommandResult:
        """Create challenge configuration: challenge create n \"xyz\"."""
        num = _validate_int(challenge_num, "challenge_num", 0)
        return self.send_raw(f"challenge create {num} {_format_quoted_path(results_dir)}")

    def challenge_boards(self, boards: int, moves: int | None = None) -> CommandResult:
        """Set boards objective: challenge boards n [moves]."""
        count = _validate_int(boards, "boards", 1)
        limit = _validate_moves(moves)
        cmd = f"challenge boards {count}" if limit is None else f"challenge boards {count} {limit}"
        return self.send_raw(cmd)

    def challenge_card(self, card: int, suit: str, moves: int | None = None) -> CommandResult:
        """Set specific card objective: challenge card cc s [moves]."""
        rank = _validate_card_rank(card)
        suit_code = _validate_suit(suit)
        limit = _validate_moves(moves)
        cmd = f"challenge card {rank} {suit_code}"
        if limit is not None:
            cmd = f"{cmd} {limit}"
        return self.send_raw(cmd)

    def challenge_cards(self, count: int, card: int, moves: int | None = None) -> CommandResult:
        """Set card-count objective: challenge cards nn cc [moves]."""
        qty = _validate_int(count, "count", 1)
        rank = _validate_card_rank(card)
        limit = _validate_moves(moves)
        cmd = f"challenge cards {qty} {rank}"
        if limit is not None:
            cmd = f"{cmd} {limit}"
        return self.send_raw(cmd)

    def challenge_stacks(self, stacks: int, moves: int | None = None) -> CommandResult:
        """Set stacks objective: challenge stacks n [moves]."""
        qty = _validate_int(stacks, "stacks", 1)
        limit = _validate_moves(moves)
        cmd = f"challenge stacks {qty}" if limit is None else f"challenge stacks {qty} {limit}"
        return self.send_raw(cmd)

    def challenge_score(
        self,
        start_score: int,
        target_score: int,
        moves: int | None = None,
    ) -> CommandResult:
        """Set score objective: challenge score mmm nnnn [moves]."""
        start = _validate_int(start_score, "start_score", 0)
        target = _validate_int(target_score, "target_score", 1)
        limit = _validate_moves(moves)
        cmd = f"challenge score {start} {target}"
        if limit is not None:
            cmd = f"{cmd} {limit}"
        return self.send_raw(cmd)

    def challenge_play(
        self,
        challenge_num: int,
        results_dir: str | Path,
        *,
        timeout: float | None = None,
    ) -> CommandResult:
        """Replay a previously solved challenge: challenge play n \"xyz\"."""
        num = _validate_int(challenge_num, "challenge_num", 0)
        return self.send_raw(
            f"challenge play {num} {_format_quoted_path(results_dir)}",
            timeout=self.wait_timeout if timeout is None else timeout,
        )

    # --- Play Mode & Solver Commands ---

    def set_version(self, game: str, variant: int | None = None) -> CommandResult:
        """Select game type and draw/suit variant."""
        return self.send_raw(_build_version_command(game, variant))

    def set_difficulty(self, difficulty: str, seed: int | None = None) -> CommandResult:
        """Set difficulty ('easy', 'moderate', 'hard') or fixed 'seed'."""
        return self.send_raw(_build_difficulty_command(difficulty, seed))

    def deal(self) -> CommandResult:
        """Generate a new game in play mode."""
        return self.send_raw("deal")

    def read_cards(self, filename: str | Path) -> CommandResult:
        """Load and deal a card file."""
        return self.send_raw(f"readcards {_format_arg_path(filename)}")

    def solve(self, *, timeout: float | None = None) -> CommandResult:
        """Start asynchronous solving and playback of currently loaded cards."""
        return self.send_raw("solve", timeout=timeout)

    def status(self) -> StatusResult:
        """Query current state (STARTSOLVE, DEALT, SOLVED, EXPOSE, CHOOSEFROM, CONFIRMCARD, or pause)."""
        result = self.send_raw("status")
        parsed_status, pause_mode = _parse_status_result(result.raw)
        return StatusResult(
            status=parsed_status,
            raw=result.raw,
            elapsed_sec=result.elapsed_sec,
            pause_mode=pause_mode,
        )

    def wait(self, *, timeout: float | None = None) -> CommandResult:
        """Wait for an asynchronous solve or run to finish."""
        effective_timeout = self.wait_timeout if timeout is None else timeout
        return self.send_raw("wait", timeout=effective_timeout)

    def solve_and_wait(
        self,
        *,
        timeout: float | None = None,
    ) -> tuple[CommandResult, CommandResult, StatusResult]:
        """Start solving, block until completion via wait, and return final status."""
        solve_res = self.solve()
        wait_res = self.wait(timeout=timeout)
        final_status = self.status()
        return solve_res, wait_res, final_status

    def run(self, *, timeout: float | None = None) -> CommandResult:
        """Step through the entire solution."""
        effective_timeout = self.wait_timeout if timeout is None else timeout
        return self.send_raw("run", timeout=effective_timeout)

    def list_solution(self, filename: str | Path) -> CommandResult:
        """Write the current solution to a file."""
        return self.send_raw(f"list {_format_arg_path(filename)}")

    def step(self, moves: int | None = None) -> CommandResult:
        """Step forwards N moves (or one move when omitted)."""
        limit = _validate_moves(moves)
        cmd = "step" if limit is None else f"step {limit}"
        return self.send_raw(cmd)

    def pause(self, milliseconds: int) -> CommandResult:
        """Pause for N milliseconds."""
        return self.send_raw(f"pause {_validate_int(milliseconds, 'milliseconds', 0)}")

    def skip_ads(self, *, timeout: float | None = None) -> CommandResult:
        """Skip adverts until the solitaire board is displayed."""
        return self.send_raw("skipads", timeout=timeout)

    def feed_card(self, card_token: str) -> CommandResult:
        """Feed in a card token when playback pauses for an unknown card."""
        cleaned = _reject_control_chars(card_token.strip(), "card_token")
        if not cleaned:
            raise ValueError("card_token must not be empty.")
        return self.send_raw(f"card {cleaned}")

    def keystroke(
        self,
        key: str,
        *,
        control: bool = False,
        alt: bool = False,
        shift: bool = False,
    ) -> CommandResult:
        """Inject a keyboard event."""
        return self.send_raw(
            _build_keystroke_command(key, control=control, alt=alt, shift=shift)
        )


def main() -> None:
    try:
        config = load_config(DEFAULT_CONFIG_PATH)
        print(f"Loaded config: {DEFAULT_CONFIG_PATH}")
        print(f"Executable:    {config.solvitaire_exe_path}")
        print(f"Results dir:   {config.results_dir}")
        print(f"Trace level:   {config.trace_level}")

        with SolvitaireClient.from_config(config) as client:
            print("=== Startup Banner ===")
            print(client.startup_banner)

            print(f"=== tracelevel {config.trace_level} ===")
            print(client.set_trace_level(config.trace_level).raw)

            print("=== status ===")
            st = client.status()
            print(f"Parsed: {st.status.value} (pause_mode={st.pause_mode})")
            print(f"Ready:  {st.is_ready_to_solve}")
            print(f"Raw:    {st.raw!r}")
    except (SolvitaireError, FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}")


if __name__ == "__main__":
    main()
