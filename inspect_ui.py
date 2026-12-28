from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from pywinauto import Desktop

PATTERN_ATTRS: tuple[tuple[str, str], ...] = (
    ("Invoke", "iface_invoke"),
    ("Toggle", "iface_toggle"),
    ("Select", "iface_selection_item"),
    ("Value", "iface_value"),
    ("Expand", "iface_expand_collapse"),
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dump Microsoft Solitaire Collection UI Automation controls via pywinauto."
    )
    parser.add_argument(
        "--title",
        default="solitaire",
        help="Case-insensitive substring matching the window title (default: 'solitaire').",
    )
    parser.add_argument(
        "--label",
        default="snapshot",
        help="Short label included in the output log filename (e.g. calendar_retry, events_hub).",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=16,
        help="Maximum child depth to traverse (default: 16).",
    )
    parser.add_argument(
        "--interactive-only",
        action="store_true",
        help="Print only nodes with a Name, AutomationId, or supported UIA pattern.",
    )
    parser.add_argument(
        "--skip-webview",
        action="store_true",
        help="Skip embedded Chrome_WidgetWin_1 WebView panes.",
    )
    parser.add_argument(
        "--focus",
        action="store_true",
        help="Focus the Solitaire window before capturing to wake the UIA tree.",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Number of attempts if zero Sgi::Gui nodes are detected (default: 3).",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=1.0,
        help="Seconds to wait between retries when zero Sgi::Gui nodes are found (default: 1.0).",
    )
    parser.add_argument(
        "--list-windows",
        action="store_true",
        help="List all visible top-level window titles and exit.",
    )
    parser.add_argument(
        "--print-all",
        action="store_true",
        help="Print every captured line to the terminal instead of only the first 40.",
    )
    return parser.parse_args()


def _safe_str(getter: Any) -> str:
    try:
        value = getter()
        return "" if value is None else str(value).strip()
    except Exception:
        return ""


def _safe_attr(obj: Any, attr: str) -> str:
    try:
        value = getattr(obj, attr, "")
        return "" if value is None else str(value).strip()
    except Exception:
        return ""


def _format_rect(ctrl: Any) -> str:
    try:
        rect = ctrl.rectangle()
        return f"({rect.left},{rect.top},{rect.width()}x{rect.height()})"
    except Exception:
        return "n/a"


def _get_runtime_id(ctrl: Any) -> tuple[int, ...] | None:
    try:
        rid = ctrl.element_info.runtime_id
        if rid is not None:
            return tuple(int(item) for item in rid)
    except Exception:
        return None
    return None


def _detect_patterns(ctrl: Any) -> list[str]:
    supported: list[str] = []
    for label, attr in PATTERN_ATTRS:
        try:
            if getattr(ctrl, attr) is not None:
                supported.append(label)
        except Exception:
            continue
    return supported


def _format_node_line(ctrl: Any, depth: int) -> tuple[str, bool, bool]:
    info = ctrl.element_info
    ctrl_type = _safe_attr(info, "control_type") or "Unknown"
    name = _safe_attr(info, "name").replace("\r", " ").replace("\n", "\\n")
    auto_id = _safe_attr(info, "automation_id")
    class_name = _safe_attr(info, "class_name")
    patterns = _detect_patterns(ctrl)
    rect = _format_rect(ctrl)

    try:
        enabled = bool(ctrl.is_enabled())
    except Exception:
        enabled = False

    indent = "  " * depth
    parts = [f"{indent}[d{depth}] {ctrl_type}"]
    if name:
        parts.append(f"Name={name!r}")
    if auto_id:
        parts.append(f"AutoId={auto_id!r}")
    if class_name:
        parts.append(f"Class={class_name!r}")
    parts.append(f"Rect={rect}")
    if patterns:
        parts.append(f"Patterns={','.join(patterns)}")
    if not enabled:
        parts.append("Disabled")

    is_interesting = bool(name or auto_id or patterns)
    is_sgi_node = class_name.startswith("Sgi::Gui")
    return " | ".join(parts), is_interesting, is_sgi_node


def _walk_tree(
    ctrl: Any,
    depth: int,
    max_depth: int,
    interactive_only: bool,
    skip_webview: bool,
    visited: set[tuple[int, ...]],
    lines: list[str],
) -> int:
    if depth > max_depth:
        return 0

    class_name = _safe_attr(ctrl.element_info, "class_name")
    if skip_webview and class_name == "Chrome_WidgetWin_1":
        return 0

    rid = _get_runtime_id(ctrl)
    if rid is not None:
        if rid in visited:
            return 0
        visited.add(rid)

    line, is_interesting, is_sgi_node = _format_node_line(ctrl, depth)
    if not interactive_only or is_interesting:
        lines.append(line)

    sgi_count = 1 if is_sgi_node else 0
    try:
        children = ctrl.children()
    except Exception:
        return sgi_count

    for child in children:
        sgi_count += _walk_tree(
            child,
            depth + 1,
            max_depth,
            interactive_only,
            skip_webview,
            visited,
            lines,
        )
    return sgi_count


def _list_top_windows(desktop: Desktop) -> list[Any]:
    return desktop.windows(visible_only=True)


def _find_matching_window(desktop: Desktop, title_substr: str) -> Any:
    needle = title_substr.strip().lower()
    matches: list[Any] = []
    for win in _list_top_windows(desktop):
        title = _safe_str(win.window_text)
        if needle in title.lower():
            matches.append(win)

    if not matches:
        available = [
            f"  - {_safe_str(w.window_text)!r} (Class={_safe_attr(w.element_info, 'class_name')!r})"
            for w in _list_top_windows(desktop)
            if _safe_str(w.window_text)
        ]
        joined = "\n".join(available) if available else "  <none>"
        raise RuntimeError(
            f"No visible window matched title substring {title_substr!r}.\n"
            f"Visible windows:\n{joined}"
        )
    return matches[0]


def _wake_window_uia(window: Any) -> None:
    try:
        window.set_focus()
        time.sleep(0.5)
    except Exception as exc:
        print(f"Warning: could not focus window ({exc}).")


def _capture_with_retries(
    desktop: Desktop,
    title_substr: str,
    args: argparse.Namespace,
) -> tuple[list[str], int, int]:
    attempts = max(args.retries, 1)
    lines: list[str] = []
    sgi_count = 0

    for attempt in range(1, attempts + 1):
        window = _find_matching_window(desktop, title_substr)
        if args.focus:
            _wake_window_uia(window)

        header = (
            f"Window: {_safe_str(window.window_text)!r} | "
            f"Class={_safe_attr(window.element_info, 'class_name')!r} | "
            f"Rect={_format_rect(window)}"
        )
        lines = [header, "=" * len(header)]
        visited: set[tuple[int, ...]] = set()
        sgi_count = _walk_tree(
            window,
            0,
            args.max_depth,
            args.interactive_only,
            args.skip_webview,
            visited,
            lines,
        )
        if sgi_count > 0:
            return lines, sgi_count, attempt
        if attempt < attempts:
            print(f"Attempt {attempt}/{attempts}: 0 Sgi::Gui nodes found; retrying...")
            time.sleep(max(args.retry_delay, 0.2))

    return lines, sgi_count, attempts


def _save_dump(base_dir: Path, label: str, lines: list[str]) -> Path:
    logs_dir = base_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    safe_label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = logs_dir / f"ui_dump_{safe_label}_{stamp}.txt"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def main() -> None:
    args = _parse_args()
    desktop = Desktop(backend="uia")

    if args.list_windows:
        for win in _list_top_windows(desktop):
            title = _safe_str(win.window_text)
            if title:
                cls = _safe_attr(win.element_info, "class_name")
                print(f"{title!r} | Class={cls!r} | Rect={_format_rect(win)}")
        return

    try:
        lines, sgi_count, attempts = _capture_with_retries(desktop, args.title, args)
    except RuntimeError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    out_path = _save_dump(Path(__file__).resolve().parent, args.label, lines)
    print(
        f"Captured {len(lines)} lines ({sgi_count} Sgi::Gui nodes, "
        f"{attempts} attempt(s)) -> {out_path}"
    )
    if sgi_count == 0:
        print(
            "Warning: no Sgi::Gui controls appeared. Try re-running with --focus "
            "after clicking once inside the Solitaire window."
        )

    preview = lines if args.print_all else lines[:40]
    for line in preview:
        print(line)
    if not args.print_all and len(lines) > 40:
        print(f"... ({len(lines) - 40} more lines in {out_path})")


if __name__ == "__main__":
    main()
    