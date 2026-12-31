# Microsoft Solitaire Achievement Solver

Automated runner for **Microsoft Solitaire Collection** (*Solitaire & Casual Games*) Daily Challenges and Events on Windows. It drives the game UI via Windows UI Automation (`pywinauto`) and delegates puzzle solving to the **`solvitairec.exe`** CLI solver.

---

## Features & Capabilities

* **Daily Challenge Automation (`run_daily.py`)**
  * **Hands free multi daily challenge completions for Achivements.**
  * Starts from either the **Daily Challenges Calendar** view or a specific **Day** view.
  * Supports running a single day (`--day`), a date range (`--start-day`, `--end-day`, capped automatically at today or the end of the month), newest-first ordering (`--newest-first`), and day/challenge limits (`--max-days`, `--max-challenges`).
  * Can optionally re-run already completed days and puzzles (`--include-completed`).
* **Event Automation (`run_events.py`)**
  * **Hands free multi event completions for Achivements.**
  * Starts from the **Events Hub**, the **"Choose a challenge"** modal, or an active **Event Award** popup.
  * Supports filtering specific challenge numbers (`--only`, `--start-from`, `--end-at`) and limiting attempts (`--max-challenges`).
  * Automatically detects and dismisses one or more **Event Award** popups (distinguishing them from the challenge picker modal that shares the same UIA `AutoId`).
* **Resilient Execution & Recovery**
  * **Live Win-Overlay Monitoring:** Polls the UI for challenge/event complete, **LEVEL-UP!**, and **Reward Unlocked!** milestone dialogs (such as new card backs earned from leveling up) upon completing a puzzle and closes them without applying new rewards. If `solvitairec.exe` enters a post-solution hamburger-menu loop, it is force-terminated and restarted cleanly for the next puzzle.
  * **Continue on Failure:** If a puzzle fails or desyncs (e.g., `Stack mismatch`), the runner moves on to the next challenge by default (override with `--stop-on-fail`).
  * **Live Logging & Run Summaries:** Writes timestamped run logs to `logs/<prefix>_<timestamp>.log` and live raw `solvitairec.exe` stdout/stderr traces to `logs/solvitaire_<prefix>_<timestamp>.log`. At the end of each run, the log appends a summary with total runtime, completed counts, average runtimes by game mode and challenge type, and a list of excluded (skipped, failed, or timed-out) attempts with reasons. The runtime averages over several months of daily challenge runs were used to determine the most time efficient puzzles to complete for achieving the Gold/Silver/Bronze medals.
* **Flexible Filtering**
  * Filter by allowed game modes (`--modes`) or excluded challenge types (`--skip-types`) on the command line.
  * Configure mode-specific exclusions in `config.json` via `skip_mode_types` (for example, skipping only **Spider Score Challenges** while allowing all other Score Challenges and Spider challenges).

---

## Requirements

* **Operating System:** Windows 10 or Windows 11 (required for `pywinauto` UIA backend, `tasklist`, and `taskkill`).
* **Python:** Python 3.10+ (uses modern type union syntax `X | Y`).
* **Python Packages:**
  * `pywinauto`
* **Applications:**
  * **Microsoft Solitaire Collection** (*Solitaire & Casual Games*), window title exact match: `Solitaire & Casual Games` (`ApplicationFrameWindow`). Premium highly recommended for no ads, which will interrupt the scripts.
  * **Solvitaire** https://www.solvitaire.com/solvitaire/introduction.jsp (specifically `solvitairec.exe`, tested primarily on `v5.2.0` and `v5.3.5 beta`; the CLI is bugged in `v5.3.3` and is **not** compatible, do not use this version). A paid license is required (a one-time small fee and well worth it if you are an achievement hunter, **I am not sponsored**). 
* **Permissions:** Run your `cmd` session as **Administrator** if Solvitaire or `solvitairec.exe` requires elevated input/UI automation privileges.

---

## Setup Instructions

### 1. Download the Repository and Open a Terminal

Clone the repository (or download and extract it) to a folder of your choice, then open **Command Prompt (`cmd`)** inside that folder. For example:

#### Example CLI Commands

```bat
git clone <repository-url>
cd solvitaire-auto
```

*(If you already downloaded the project elsewhere, just `cd` into your local project folder instead.)*

### 2. Create and Activate a Virtual Environment

Create an isolated Python virtual environment in `.venv` so project dependencies do not interfere with your global Python installation, then activate it:

#### Example CLI Commands

```bat
python -m venv .venv
.venv\Scripts\activate.bat
```

Once activated, your prompt will show `(.venv)` at the start of the line. You will need to re-run `.venv\Scripts\activate.bat` whenever you open a new `cmd` window to use the scripts.

### 3. Install Dependencies

With the virtual environment active, install `pywinauto`:

#### Example CLI Commands

```bat
pip install pywinauto
```

### 4. Configure `config.json`

Create or edit `config.json` in the root of your project folder (next to `run_daily.py` and `run_events.py`). Point `solvitaire_exe_path` to the full path of `solvitairec.exe` on your machine—remember to escape backslashes (`\\`) inside JSON strings. This default setup is intended for speedrunning Gold Medals for the daily challenge months (slow, time inefficient game modes are skipped). Spider score puzzles have been excluded by default as well; bugs in the `solvitairec.exe` CLI API were found during development which made running those fail most of the time. It is recommended to solve those using the `solvitairec.exe` GUI or using a later version of `solvitairec.exe` where this issue has been patched instead. Modify `daily_skip_mode_difficulties` and `skip_mode_types` if you need to run other modes.

```json
{
  "solvitaire_exe_path": "D:\\Solvitaire\\solvitairec.exe",
  "trace_level": 5,
  "working_dir": null,
  "results_dir": "D:\\source\\solvitaire-auto\\results",
  "startup_timeout": 30.0,
  "command_timeout": 30.0,
  "win_wait_timeout": 12.0,
  "win_dismiss_timeout": 35.0,
  "level_up_dismiss_timeout": 10.0,
  "win_screen_close_timeout": 15.0,
  "win_poll_interval": 1.0,
  "win_overlay_grace_sec": 2.0,
  "exit_game_timeout": 15.0,
  "exit_game_retry_interval": 2.5,
  "exit_game_max_attempts": 3,
  "skip_mode_types": {
    "spider": ["score"]
  },
  "daily_skip_mode_difficulties": {
    "klondike": ["*"],
    "spider": ["*"],
    "tripeaks": ["*"]
  },
  "wait_timeout": 900.0,
  "line_ending": "\n"
}
```
---

## Optional Verification & Troubleshooting

If you are having issues, you can do the following to narrow down the issue:

1. **Test Solvitaire CLI connection:**

   #### Example CLI Commands

   ```bat
   python solvitaire_client.py
   ```
   Confirms `config.json` loads properly, `solvitairec.exe` starts, `trace_level` is applied, and `status` returns `STARTSOLVE`.

2. **Test UI Automation screen detection:**
   Open Microsoft Solitaire Collection to the Calendar, Day view, Events Hub, Challenge Objective, or an active puzzle board, then run:

   #### Example CLI Commands

   ```bat
   python msft_ui.py
   ```
   Confirms the script locks onto the exact `Solitaire & Casual Games` `ApplicationFrameWindow` and detects the current screen state.

---

## Usage

### Daily Challenges - Fully Autonomous (`run_daily.py`)

Navigate to the **Daily Challenges Calendar** tab or a specific **Day** tab first.

| Parameter | Description |
| :--- | :--- |
| `--day <int>` | Run only this day number in the visible month (cannot be combined with `--start-day` or `--end-day`). |
| `--start-day <int>` | Starting day of the month to include (automatically switches to the Calendar tab if started from a Day tab). |
| `--end-day <int>` | Ending day of the month to include (defaults to the month's final day, or today if in the current month). |
| `--newest-first` | Process incomplete Calendar days from newest to oldest. |
| `--max-days <int>` | Stop after processing this many days. |
| `--max-challenges <int>` | Stop after processing this many attempted challenges. |
| `--include-completed` | Ignore completion state and include already-completed days and challenges. |
| `--modes <csv>` | Only run matching game modes (e.g., `--modes klondike,spider`). |
| `--skip-types <csv>` | Skip matching challenge type substrings across all modes (e.g., `--skip-types score,stack`). |
| `--dry-run` | Open popups, log parsed Solvitaire commands, and click Cancel without playing. |
| `--stop-on-fail` | Stop and leave the board and `solvitairec.exe` open when a puzzle fails instead of continuing. |
| `--config <path>` | Path to an alternate `config.json` file (default: `config.json`). |
| `--exe-path <path>` | Override `solvitaire_exe_path` from `config.json`. |
| `--win-timeout <sec>` | Seconds to wait for a win overlay after `wait()` returns (default: `12.0`). |
| `--dismiss-timeout <sec>` | Seconds to wait for win/level-up animations and buttons to clear (default: `35.0`). |
| `--exit-timeout <sec>` | Seconds to wait when exiting a failed puzzle via **Back → End Game** (default: `15.0`). |

#### Example CLI Commands

```bat
# Recommended parameters for achievements
python run_daily.py --start-day 1 --end-day 10

# Run all incomplete challenges in the given month
python run_daily.py

# Dry run a date range (parses goals and clicks Cancel without playing)
python run_daily.py --start-day 16 --end-day 20 --dry-run

# Run from day 16 through today (or end of month for past months)
python run_daily.py --start-day 16

# Run a single day, including already-completed puzzles
python run_daily.py --day 16 --include-completed --max-challenges 2

# Run newest-first, stopping on the first failure for inspection
python run_daily.py --newest-first --stop-on-fail
```

### Events - Fully Autonomous (`run_events.py`)

Navigate to the **Events Hub** or the **"Choose a challenge"** modal first.

| Parameter | Description |
| :--- | :--- |
| `--only <csv>` | Comma-separated challenge numbers to run (e.g., `--only 3,4,7`). |
| `--start-from <int>` | Lowest challenge number to include. |
| `--end-at <int>` | Highest challenge number to include. |
| `--max-challenges <int>` | Stop after processing this many attempted challenges. |
| `--modes <csv>` | Only run matching game modes (e.g., `--modes klondike,spider`). |
| `--skip-types <csv>` | Skip matching challenge type substrings across all modes (e.g., `--skip-types score,stack`). |
| `--dry-run` | Select tiles, click PLAY!, log parsed Solvitaire commands, and click Cancel. |
| `--stop-on-fail` | Stop and leave the board and `solvitairec.exe` open when a puzzle fails instead of continuing. |
| `--config <path>` | Path to an alternate `config.json` file (default: `config.json`). |
| `--exe-path <path>` | Override `solvitaire_exe_path` from `config.json`. |
| `--win-timeout <sec>` | Seconds to wait for a win overlay after `wait()` returns (default: `12.0`). |
* `--dismiss-timeout <sec>`: Seconds to wait for win, level-up, and reward popups to clear (default: `35.0`).
| `--exit-timeout <sec>` | Seconds to wait when exiting a failed puzzle via **Back → End Game** (default: `15.0`). |

#### Example CLI Commands

```bat
# Run all incomplete Events for the day
python run_events.py

# Dry run all remaining Event challenges
python run_events.py --dry-run

# Run a single Event challenge smoke test
python run_events.py --max-challenges 1

# Run specific challenge numbers
python run_events.py --only 3,4,7

# Run a range of Event challenges
python run_events.py --start-from 2 --end-at 5
```

### Common CLI Flags

* `--modes <csv>`: Only run matching game modes (e.g., `--modes klondike,freecell`).
* `--skip-types <csv>`: Skip matching challenge type substrings across all modes (e.g., `--skip-types score,stack`).
* `--dry-run`: Open challenge popups, log the parsed Solvitaire command, and click Cancel.
* `--stop-on-fail`: Halt on `FAILED_TO_WIN` and leave the board and `solvitairec.exe` open for manual inspection.
* `--config <path>`: Path to an alternate `config.json`.
* `--exe-path <path>`: Override `solvitaire_exe_path` from `config.json`.
* `--win-timeout <sec>`: Seconds to wait for a win overlay after `wait()` returns (default: `12.0`).
* `--dismiss-timeout <sec>`: Seconds to wait for win, level-up, and reward popups to clear (default: `35.0`).
* `--exit-timeout <sec>`: Seconds to wait when exiting a failed puzzle via **Back → End Game** (default: `15.0`).

---

## Project Structure

* `run_daily.py` — CLI entry point for Daily Challenges (Calendar and Day views).
* `run_events.py` — CLI entry point for Events (Events Hub, picker modal, and award popups).
* `runner_common.py` — Shared execution flow, config loading, win-overlay monitoring, failure recovery, and logging.
* `msft_ui.py` — Windows UI Automation wrapper for Microsoft Solitaire Collection.
* `solvitaire_client.py` — Subprocess wrapper and config loader for `solvitairec.exe` with tree-kill process management.
* `objective_parser.py` — Parses UI challenge objective text into Solvitaire API commands.
* `config.json` — Runtime configuration for executable path, trace level, overlay/exit timeouts and retries, polling timings, and skip rules.
* `logs/` — Generated run logs (with end-of-run runtime/failure summaries) and live raw Solvitaire stdout/stderr traces.

---

## Known Limitations

* **Spider Score Challenges:** In `solvitairec.exe` v5.2.0, sometimes, the CLI does not trigger the `F2` / **End Game** reset dialog required to reset Spider boards cleanly back to the starting score before optimal replay. Skipping `{"spider": ["score"]}` in `config.json` is recommended. This issue is not present when running the solution from the `solvitairec.exe` GUI, only the CLI. This might have been fixed in later versions. There are also some other rare cases where the CLI will get stuck.
* **Post-Solution Menu Loops:** `solvitairec.exe` v5.2.0 can occasionally continue clicking the top-left hamburger menu after `Challenge Complete` appears. The runner handles this automatically by aborting the process tree once the win overlay persists past `win_overlay_grace_sec` and restarting it for the next puzzle.
* **Silent Mid-Solve Stalls:** If a puzzle appears hung during solving, the main run log stays quiet until `solvitairec.exe` finishes, hits `wait_timeout`, or exits. Check the matching live trace file (`logs\solvitaire_<prefix>_<timestamp>.log`) for timestamped solver output, or press `Ctrl+C` in `cmd` to stop the run safely.

## Disclaimers

- This is basically vibe-coded slop, but it does get the job done for 100% achievements with minimal hands on time.

---

*This is a personal automation project for Microsoft Solitaire Daily Challenges and Events requiring Solvitaire. It is provided as-is, and some modes may require manual intervention.*