#!/usr/bin/env python3
"""
jPOS Log Viewer — A terminal UI for navigating large jPOS log files.

Usage:
    python log_viewer.py [logfile.log]

If no file is specified, picks the first .log file in the current directory.
"""

import sys
import os
import re
import glob
import gzip
import shutil
import tempfile
import asyncio
import bisect
import mmap
from datetime import datetime
from typing import Optional

from textual import work, events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.geometry import Size
from textual.screen import ModalScreen, Screen
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Static,
    Switch,
    Checkbox,
    ProgressBar,
    OptionList,
)
from textual.widgets.option_list import Option
from textual.message import Message
from textual.reactive import reactive

from rich.text import Text
from rich.markup import escape as _escape_markup

from parser import (
    LogEntry,
    index_entries,
    index_incremental,
    read_entry_body,
)
from formatter import format_entry


# ─── Color scheme for log types ───────────────────────────────────────────────

TYPE_STYLES = {
    "exception": "bold red",
    "error": "red",
    "warn": "yellow",
    "abort": "magenta",
    "commit": "cyan",
    "info": "green",
}

# Short text badges shown next to the log type (no emojis).
TYPE_BADGES = {
    "exception": "EXC",
    "error": "ERR",
    "warn": "WRN",
    "abort": "ABT",
    "commit": "CMT",
    "info": "INF",
    "debug": "DBG",
    "trace": "TRC",
}


def _fmt_size(size_bytes):
    """Format file size in human-readable form."""
    sz = float(size_bytes)
    for unit in ['B', 'KB', 'MB', 'GB']:
        if sz < 1024:
            return f"{sz:.1f} {unit}"
        sz /= 1024
    return f"{sz:.1f} TB"


# ─── Help Screen ──────────────────────────────────────────────────────────────

HELP_TEXT = """\
[b]NAVIGATION[/b]
  j / k   or  Down / Up   Move down / up
  PgDn / PgUp             Page down / up
  g / G                   Jump to first / last entry
  Enter                   Open the selected entry (detail view)
  t                       Jump to a timestamp

[b]COLUMNS[/b]
  #         entry number ( >> marks a bookmark )
  Status    log level: INFO / COMMIT / ABORT / WARN / ERROR / EXCEPTION
  RC        response code on failed (abort/error) transactions
  Lifespan  how long the transaction took
  TxnMgr    jPOS transaction manager
  ApiName   UPI API name

[b]SEARCH[/b]  (full text, across the whole file)
  /                       Open search bar (type, then Enter to run)
  n / N                   Next / previous match
  Ctrl+R                  Toggle regex / plain-text mode

[b]FILTER[/b]   (f opens the panel; Enter applies, Esc closes)
  Status checkboxes       Show / hide each log level
  API name contains       e.g. RESPHBT, LISTACCOUNT
  Transaction ID contains e.g. MABSRE8d39...
  Time range              From / To as HH:MM:SS
  c                       Clear all filters

[b]FILES[/b]  (open a folder to browse all its .log files)
  o                       Open the file picker
  ] / \\[                   Next / previous file in the folder

[b]LIVE FOLLOW[/b]  (tail -f — new entries appear automatically)
  F                       Follow: jump to tail and auto-scroll
  Esc                     Stop following
  Q                       Stop following, or quit if not following

[b]ACTIONS[/b]
  m                       Bookmark / unbookmark current entry
  '                       Jump to next bookmark
  y                       Copy current entry to clipboard
  e                       Export filtered entries to a chosen path
  ?                       Toggle this help
  Q                       Quit

[b]DETAIL VIEW[/b]  (when an entry is open)
  r                       Toggle pretty (reflowed XML/JSON) / raw
  /   n / N               Search within the entry
  y                       Copy this entry to clipboard
  e                       Export this entry to a chosen path
  j k  g G  PgUp PgDn     Scroll
  Esc / q                 Back to the list

[b]COPYING TEXT[/b]
  y                       Copy the whole current / opened entry
  Shift + drag            Select text with the terminal, then use the
                          terminal's copy (e.g. Ctrl+Shift+C in Ghostty)

[dim]Press Esc, q or ? to close this help[/dim]\
"""


class HelpScreen(ModalScreen[None]):
    """Full-screen help overlay."""

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
        Binding("question_mark", "dismiss", "Close"),
        Binding("q", "dismiss", "Close"),
    ]

    DEFAULT_CSS = """
    HelpScreen {
        align: center middle;
    }
    HelpScreen > Vertical {
        width: 72;
        max-width: 95%;
        height: auto;
        max-height: 95%;
        background: $surface;
        border: heavy $accent;
        padding: 1 2;
    }
    HelpScreen #help-title {
        width: 100%;
        text-align: center;
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    HelpScreen #help-body {
        width: 100%;
        height: auto;
    }
    HelpScreen Static {
        width: 100%;
        color: $text;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("jPOS Log Viewer — Keyboard Shortcuts", id="help-title")
            with VerticalScroll(id="help-body"):
                yield Static(HELP_TEXT, markup=True)


# ─── Detail body viewer ───────────────────────────────────────────────────────

# Highlight rules applied per visible line (compiled once).
_HL_COMMENT = re.compile(r'(<!--.*?-->)')
_HL_TAG = re.compile(r'(</?[a-zA-Z0-9_\-:]+)')
_HL_ATTR = re.compile(r'([a-zA-Z0-9_\-:]+="[^"]*")')
_HL_CLOSE = re.compile(r'(/?>)')
_HL_JSONKEY = re.compile(r'("[^"]+"\s*:)')
_HL_STEP = re.compile(r'(\([a-zA-Z0-9 _\-]+=>\))')           # jPOS "(step =>)" markers
_HL_CONST = re.compile(r'(o\.j\.q\.Constants\.\w+:|LOGEVT:|ApiName\b)')


class LogView(ScrollView):
    """A line-virtualized viewer for a single (possibly huge) log entry.

    Only the visible lines are highlighted and rendered, so opening a 500 KB
    entry is instant regardless of its size.
    """

    # App-level text selection can't map drag coordinates onto this virtualized
    # widget (it ends up selecting everything), so it's disabled. Use the
    # terminal's own selection (Shift+drag) to grab arbitrary text, or `y` to
    # copy the whole entry.
    ALLOW_SELECT = False

    COMPONENT_CLASSES = {"logview--linenum"}

    BINDINGS = [
        Binding("j", "scroll_down", "Down", show=False),
        Binding("k", "scroll_up", "Up", show=False),
        Binding("g", "scroll_home", "Top", show=False),
        Binding("G", "scroll_end", "Bottom", show=False),
    ]

    # Cap line width: a single raw line can be hundreds of KB, but anything past
    # this is unreadable anyway (that is what "pretty" view is for) and bounds the
    # work per line. Also caps the horizontal scroll extent.
    _RENDER_WIDTH = 4000

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._lines: list[str] = []
        self._highlight_query: str = ""
        self._current_match_line: int = -1
        self._strip_cache: dict[int, Strip] = {}

    def set_lines(self, lines: list[str]) -> None:
        self._lines = lines
        self._strip_cache.clear()
        widest = min(max((len(l) for l in lines), default=0) + 8, self._RENDER_WIDTH)
        self.virtual_size = Size(widest, len(lines))
        self.scroll_to(x=0, y=0, animate=False)
        self.refresh()

    def set_highlight(self, query: str, current_match_line: int) -> None:
        self._highlight_query = query
        self._current_match_line = current_match_line
        self._strip_cache.clear()       # highlighting changed; drop cached strips
        self.refresh()

    def _highlight_line(self, idx: int, line: str) -> Text:
        text = Text(f"{idx + 1:5} │ ", style="dim white", no_wrap=True, overflow="ignore")
        body = Text(line, no_wrap=True, overflow="ignore")
        body.highlight_regex(_HL_COMMENT, style="italic green")
        body.highlight_regex(_HL_CONST, style="bold magenta")
        body.highlight_regex(_HL_STEP, style="bold blue")
        body.highlight_regex(_HL_JSONKEY, style="cyan")
        body.highlight_regex(_HL_TAG, style="bold cyan")
        body.highlight_regex(_HL_ATTR, style="yellow")
        body.highlight_regex(_HL_CLOSE, style="bold cyan")
        if self._highlight_query:
            style = "bold white on red" if idx == self._current_match_line else "bold black on yellow"
            try:
                body.highlight_regex(re.compile(re.escape(self._highlight_query), re.IGNORECASE), style=style)
            except re.error:
                pass
        text.append_text(body)
        return text

    def _line_strip(self, idx: int) -> Strip:
        """Full (uncropped) strip for one line, cached and built lazily."""
        strip = self._strip_cache.get(idx)
        if strip is None:
            line = self._lines[idx][: self._RENDER_WIDTH]
            text = self._highlight_line(idx, line)
            # Render at the line's own width (not the cap) so short lines are
            # cheap — only the rare giant raw line approaches _RENDER_WIDTH.
            width = min(len(text.plain), self._RENDER_WIDTH)
            options = self.app.console.options.update(width=max(width, 1), height=1)
            rendered = self.app.console.render_lines(text, options, pad=False)
            strip = Strip(rendered[0]) if rendered else Strip.blank(0)
            self._strip_cache[idx] = strip
        return strip

    def render_line(self, y: int) -> Strip:
        scroll_x, scroll_y = self.scroll_offset
        idx = scroll_y + y
        width = self.size.width
        if idx < 0 or idx >= len(self._lines):
            return Strip.blank(width)
        # Crop the cached full-line strip to the visible horizontal window.
        return self._line_strip(idx).crop(scroll_x, scroll_x + width).adjust_cell_length(width)

    # Instant (non-animated) scrolling — snappier for a log pager.
    def action_scroll_down(self) -> None:
        self.scroll_down(animate=False)

    def action_scroll_up(self) -> None:
        self.scroll_up(animate=False)

    def action_page_down(self) -> None:
        self.scroll_page_down(animate=False)

    def action_page_up(self) -> None:
        self.scroll_page_up(animate=False)

    def action_scroll_home(self) -> None:
        self.scroll_home(animate=False)

    def action_scroll_end(self) -> None:
        self.scroll_end(animate=False)


# ─── Detail Screen ────────────────────────────────────────────────────────────

class DetailScreen(ModalScreen[None]):
    """Shows full detail of a single log entry with vim/less style syntax and search highlighting."""

    BINDINGS = [
        Binding("escape", "handle_escape", "Back/Close Search"),
        Binding("q", "dismiss", "Back"),
        Binding("slash", "open_search", "Search"),
        Binding("n", "next_match", "Next Match"),
        Binding("N", "prev_match", "Prev Match"),
        Binding("e", "export_entry", "Export"),
        Binding("y", "copy_entry", "Copy"),
        Binding("r", "toggle_view", "Raw/Pretty"),
    ]

    DEFAULT_CSS = """
    DetailScreen {
        align: center middle;
    }
    DetailScreen > Vertical {
        width: 100%;
        height: 100%;
        background: $surface;
        border: none;
        padding: 0 1;
    }
    DetailScreen #detail-header {
        height: auto;
        max-height: 5;
        color: $text;
        text-style: bold;
        padding: 0 1 1 1;
        border-bottom: heavy $accent;
        margin-bottom: 1;
    }
    DetailScreen #detail-body {
        height: 1fr;
        border: none;
        padding: 0;
    }
    DetailScreen #detail-search-bar {
        height: 1;
        background: $surface;
        display: none;
        padding: 0;
    }
    DetailScreen #detail-search-bar.visible {
        display: block;
    }
    DetailScreen #detail-search-prompt {
        width: 1;
        height: 1;
        color: $accent;
        text-style: bold;
    }
    DetailScreen #detail-search-input {
        width: 1fr;
        height: 1;
        border: none;
        background: transparent;
        padding: 0;
    }
    DetailScreen #detail-search-info {
        width: auto;
        height: 1;
        color: $text-muted;
        padding: 0 1;
    }
    """

    def __init__(self, entry: LogEntry, filepath: str, export_dir: Optional[str] = None) -> None:
        super().__init__()
        self.entry = entry
        self.filepath = filepath
        # Where "export this entry" defaults to. For a .gz source ``filepath`` is
        # a temp file, so the caller passes the original file's folder here.
        self.export_dir = export_dir or (os.path.dirname(filepath) or ".")
        self.search_query = ""
        self.match_indices = []
        self.current_match_idx = -1
        self.view_mode = "pretty"               # "pretty" (reflowed) or "raw"
        self.raw_body = read_entry_body(filepath, entry)
        self.display_body = format_entry(self.raw_body)

    def _build_header(self) -> str:
        e = self.entry
        badge = TYPE_BADGES.get(e.log_type, e.log_type[:3].upper())
        style_name = TYPE_STYLES.get(e.log_type, "white")
        mode = "PRETTY" if self.view_mode == "pretty" else "RAW"

        # The header is rendered with Rich markup, so any dynamic value that
        # contains "[...]" (e.g. a JSON-ish payload) would be mis-parsed as a
        # markup tag and could crash the renderer. Escape all entry-derived text.
        def esc(value) -> str:
            return _escape_markup(str(value)) if value else ""

        header_text = (
            f"[{style_name}]{badge} {e.log_type.upper()}[/]  "
            f"| {esc(e.timestamp)}  | {esc(e.realm)}  | {esc(e.lifespan) or '--'}  | Line {e.line_number}"
            f"  | View: [b]{mode}[/] (r)"
        )
        line2 = []
        if e.txn_manager:
            line2.append(f"TxnMgr: {esc(e.txn_manager)}")
        line2.append(f"API: {esc(e.api_name) or '--'}")
        if e.txn_id:
            line2.append(f"TxnID: {esc(e.txn_id)}")
        if line2:
            header_text += "\n" + "  | ".join(line2)
        if e.rc or e.extrc:
            header_text += f"\n[bold red]RC: {esc(e.rc) or '--'}  | EXTRC: {esc(e.extrc) or '--'}[/]"
        return header_text

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self._build_header(), id="detail-header", markup=True)
            yield LogView(id="detail-body")
            with Horizontal(id="detail-search-bar"):
                yield Static("/", id="detail-search-prompt")
                yield Input(placeholder="", id="detail-search-input")
                yield Static("", id="detail-search-info")

    def on_mount(self) -> None:
        self._load_lines()
        # Focus the text body viewport by default so bindings work instantly
        self.query_one("#detail-body", LogView).focus()

    @property
    def body_text(self) -> str:
        """The text currently being displayed (depends on the view mode)."""
        return self.display_body if self.view_mode == "pretty" else self.raw_body

    def _load_lines(self) -> None:
        """Push the current view's lines into the viewer and re-apply highlight."""
        lv = self.query_one("#detail-body", LogView)
        lv.set_lines(self.body_text.splitlines())
        self._apply_highlight()

    def _apply_highlight(self) -> None:
        lv = self.query_one("#detail-body", LogView)
        current_line = -1
        if self.match_indices and 0 <= self.current_match_idx < len(self.match_indices):
            current_line = self.match_indices[self.current_match_idx]
        lv.set_highlight(self.search_query, current_line)

    def action_toggle_view(self) -> None:
        self.view_mode = "raw" if self.view_mode == "pretty" else "pretty"
        self.query_one("#detail-header", Static).update(self._build_header())
        # Line numbers differ between views, so reload lines and recompute matches.
        self._load_lines()
        if self.search_query:
            self.perform_search(scroll=True)

    def action_handle_escape(self) -> None:
        search_bar = self.query_one("#detail-search-bar", Horizontal)
        if search_bar.has_class("visible"):
            # Close search box, reset highlighting
            search_bar.remove_class("visible")
            self.query_one("#detail-search-input", Input).value = ""
            self.search_query = ""
            self.perform_search(scroll=False)
            self.query_one("#detail-body", LogView).focus()
        else:
            # If search is closed but we have active search highlights, clear them first (like vim :nohl)
            if self.search_query:
                self.search_query = ""
                self.perform_search(scroll=False)
            else:
                # Standard exit back to dashboard
                self.dismiss()

    def action_open_search(self) -> None:
        search_bar = self.query_one("#detail-search-bar", Horizontal)
        search_bar.add_class("visible")
        search_input = self.query_one("#detail-search-input", Input)
        search_input.value = ""
        # The bar was display:none until just now; focus only after it is laid out,
        # otherwise the input cannot take focus and keys leak to screen bindings.
        self.call_after_refresh(search_input.focus)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "detail-search-input":
            self.search_query = event.value.strip()
            # Perform search live as user types, but don't jump scroll positioning
            self.perform_search(scroll=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "detail-search-input":
            # Search submitted, hide prompt bar and jump focus back to text viewport
            search_bar = self.query_one("#detail-search-bar", Horizontal)
            search_bar.remove_class("visible")
            if self.match_indices:
                self.current_match_idx = 0
                self.scroll_to_match()
                self._apply_highlight()
            self.query_one("#detail-body", LogView).focus()

    def perform_search(self, scroll: bool = True) -> None:
        lines = self.body_text.splitlines()
        self.match_indices = []
        if self.search_query:
            query_lower = self.search_query.lower()
            for idx, line in enumerate(lines):
                if query_lower in line.lower():
                    self.match_indices.append(idx)
            
            if self.match_indices:
                if self.current_match_idx == -1 or self.current_match_idx >= len(self.match_indices):
                    self.current_match_idx = 0
                if scroll:
                    self.scroll_to_match()
            else:
                self.current_match_idx = -1
        else:
            self.current_match_idx = -1

        self._apply_highlight()
        self.update_search_info()

    def scroll_to_match(self) -> None:
        if self.match_indices and 0 <= self.current_match_idx < len(self.match_indices):
            line_idx = self.match_indices[self.current_match_idx]
            body_container = self.query_one("#detail-body", LogView)
            body_container.scroll_to(y=max(0, line_idx - 5), animate=False)

    def update_search_info(self) -> None:
        info_label = self.query_one("#detail-search-info", Static)
        if self.search_query:
            num_matches = len(self.match_indices)
            if num_matches > 0:
                info_label.update(f"Match {self.current_match_idx + 1} of {num_matches}")
            else:
                info_label.update("No matches found")
        else:
            info_label.update("")

    def action_next_match(self) -> None:
        if self.match_indices:
            self.current_match_idx = (self.current_match_idx + 1) % len(self.match_indices)
            self.scroll_to_match()
            self._apply_highlight()
            self.update_search_info()

    def action_prev_match(self) -> None:
        if self.match_indices:
            self.current_match_idx = (self.current_match_idx - 1) % len(self.match_indices)
            self.scroll_to_match()
            self._apply_highlight()
            self.update_search_info()

    def action_copy_entry(self) -> None:
        """Copy the open entry (current view) to the clipboard."""
        self.app.copy_text(self.body_text, f"Copied entry #{self.entry.index} ({self.view_mode})")

    def action_export_entry(self) -> None:
        """Export the currently open log entry to a path chosen by the user.

        Exports whatever is on screen: the reflowed text in pretty view, or the
        verbatim original in raw view.
        """
        e = self.entry
        default_name = f"log_entry_{e.index}.xml"
        default_path = os.path.join(self.export_dir, default_name)
        body = self.body_text

        def on_result(dest: str) -> None:
            if not dest:
                return
            dest = os.path.expanduser(dest.strip())
            # If a directory was given, append the default filename.
            if os.path.isdir(dest) or dest.endswith(os.sep):
                dest = os.path.join(dest, default_name)
            try:
                parent = os.path.dirname(dest)
                if parent and not os.path.exists(parent):
                    os.makedirs(parent, exist_ok=True)
                with open(dest, "w", encoding="utf-8") as f:
                    f.write(body)
                    if not body.endswith("\n"):
                        f.write("\n")
                self.app.notify(f"Saved entry to {dest}", severity="information")
            except Exception as exc:
                self.app.notify(f"Export failed: {exc}", severity="error")

        self.app.push_screen(
            ExportPathScreen(default_path, title=f"Export this entry ({self.view_mode})"),
            callback=on_result,
        )


# ─── Export Path Screen ──────────────────────────────────────────────────────

class ExportPathScreen(ModalScreen[str]):
    """Dialog asking the user where to save an export."""

    BINDINGS = [
        Binding("escape", "dismiss_empty", "Cancel"),
    ]

    DEFAULT_CSS = """
    ExportPathScreen {
        align: center middle;
    }
    ExportPathScreen > Vertical {
        width: 80;
        max-width: 90%;
        height: auto;
        background: $surface;
        border: heavy $accent;
        padding: 1 2;
    }
    ExportPathScreen .title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    ExportPathScreen Input {
        margin-top: 1;
    }
    ExportPathScreen .hint {
        color: $text-muted;
        margin-top: 1;
    }
    """

    def __init__(self, default_path: str, title: str = "Export") -> None:
        super().__init__()
        self.default_path = default_path
        self.title_text = title

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.title_text, classes="title")
            yield Static("Enter a destination path (file or directory):")
            yield Input(value=self.default_path, id="export-path-input")
            yield Static("Enter to save  -  Esc to cancel", classes="hint")

    def on_mount(self) -> None:
        inp = self.query_one("#export-path-input", Input)
        inp.focus()
        # Place the cursor at the end so the path is easy to edit.
        inp.cursor_position = len(inp.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_dismiss_empty(self) -> None:
        self.dismiss("")


# ─── File Picker Screen ──────────────────────────────────────────────────────

class FilePickerScreen(ModalScreen[Optional[str]]):
    """Pick a log file from the current folder to open."""

    BINDINGS = [
        Binding("escape", "dismiss_none", "Cancel"),
    ]

    DEFAULT_CSS = """
    FilePickerScreen {
        align: center middle;
    }
    FilePickerScreen > Vertical {
        width: 80;
        max-width: 95%;
        height: auto;
        max-height: 80%;
        background: $surface;
        border: heavy $accent;
        padding: 1 2;
    }
    FilePickerScreen .title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    FilePickerScreen OptionList {
        height: auto;
        max-height: 24;
        border: none;
        background: $surface;
    }
    """

    def __init__(self, files: list[str], current: str) -> None:
        super().__init__()
        self.files = files
        self.current = current

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f"Open log file  ({len(self.files)} in folder)", classes="title")
            options = []
            for path in self.files:
                try:
                    size = _fmt_size(os.path.getsize(path))
                except OSError:
                    size = "?"
                marker = "> " if os.path.abspath(path) == os.path.abspath(self.current) else "  "
                options.append(Option(f"{marker}{os.path.basename(path):<48} {size:>10}", id=path))
            yield OptionList(*options, id="file-list")

    def on_mount(self) -> None:
        ol = self.query_one("#file-list", OptionList)
        ol.focus()
        for i, path in enumerate(self.files):
            if os.path.abspath(path) == os.path.abspath(self.current):
                ol.highlighted = i
                break

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_dismiss_none(self) -> None:
        self.dismiss(None)


# ─── Timestamp Jump Screen ───────────────────────────────────────────────────

class TimestampJumpScreen(ModalScreen[str]):
    """Dialog to jump to a specific timestamp."""

    BINDINGS = [
        Binding("escape", "dismiss_empty", "Cancel"),
    ]

    DEFAULT_CSS = """
    TimestampJumpScreen {
        align: center middle;
    }
    TimestampJumpScreen > Vertical {
        width: 60;
        height: 11;
        background: $surface;
        border: heavy $accent;
        padding: 1 2;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Jump to Timestamp", classes="title")
            yield Static("Format: YYYY-MM-DDTHH:MM:SS or HH:MM:SS")
            yield Input(placeholder="e.g. 2026-03-30T12:00:00 or 12:00:00", id="ts-input")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_dismiss_empty(self) -> None:
        self.dismiss("")


# ─── Filter Panel ─────────────────────────────────────────────────────────────

class FilterPanel(Container):
    """Sidebar filter panel."""

    DEFAULT_CSS = """
    FilterPanel {
        width: 42;
        height: 100%;
        background: $surface;
        border-left: heavy $accent;
        padding: 1 2;
        dock: right;
        display: none;
        overflow-y: auto;
    }
    FilterPanel.visible {
        display: block;
    }
    FilterPanel .filter-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    FilterPanel .filter-section {
        color: $text-muted;
        text-style: bold;
        margin-top: 1;
    }
    FilterPanel Checkbox {
        height: 1;
        border: none;
        padding: 0;
        background: transparent;
    }
    FilterPanel Checkbox:focus {
        border: none;
    }
    FilterPanel Input {
        margin-top: 0;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static("Filters", classes="filter-title")

        yield Static("Status", classes="filter-section")
        for lt in ["info", "commit", "abort", "warn", "error", "exception"]:
            yield Checkbox(lt.upper(), value=True, id=f"filter-{lt}")

        yield Static("API name contains", classes="filter-section")
        yield Input(placeholder="e.g. RESPHBT, LISTACCOUNT", id="filter-api")

        yield Static("Transaction ID contains", classes="filter-section")
        yield Input(placeholder="e.g. MABSRE8d39...", id="filter-txnid")

        yield Static("Time range (HH:MM:SS)", classes="filter-section")
        yield Input(placeholder="From", id="filter-time-from")
        yield Input(placeholder="To", id="filter-time-to")


# ─── Widgets ─────────────────────────────────────────────────────────────────

class LogDataTable(DataTable):
    """DataTable that asks the app to refit its last column whenever it resizes."""

    def on_resize(self, event: events.Resize) -> None:
        app = self.app
        stretch = getattr(app, "_stretch_last_column", None)
        if stretch is not None:
            # event.size is this table's new width — use it directly to avoid
            # reading a stale size mid-layout.
            stretch(event.size.width)


# ─── Main Application ────────────────────────────────────────────────────────

class LogViewerApp(App):
    """jPOS Log Viewer -- TUI for navigating large log files."""

    TITLE = "jPOS Log Viewer"
    SUB_TITLE = ""

    CSS = """
    Screen {
        background: $surface;
    }

    #main-container {
        height: 1fr;
    }

    #log-table {
        height: 1fr;
    }

    #loading-container {
        align: center middle;
        height: 100%;
        width: 100%;
    }

    #loading-label {
        text-align: center;
        margin-bottom: 1;
        text-style: bold;
        color: $accent;
    }

    #loading-progress {
        width: 60;
    }

    #loading-stats {
        text-align: center;
        margin-top: 1;
        color: $text-muted;
    }

    #search-bar {
        height: 3;
        background: $boost;
        border-top: heavy $accent;
        display: none;
        padding: 0 2;
    }

    #search-bar.visible {
        display: block;
    }

    #search-prompt {
        width: auto;
        height: 3;
        color: $accent;
        text-style: bold;
        padding: 0 1 0 0;
        content-align: center middle;
    }

    #search-input {
        width: 1fr;
        height: 3;
        border: none;
    }

    #regex-label {
        width: auto;
        padding: 0 2;
        background: $accent-muted;
        color: $text;
        text-style: bold;
        margin-left: 2;
        content-align: center middle;
    }

    #search-info {
        width: auto;
        min-width: 20;
        padding: 0 2;
        color: $text-muted;
        content-align: right middle;
    }

    #status-bar {
        dock: bottom;
        height: 1;
        background: $primary;
        color: $text;
        padding: 0 2;
    }

    DataTable {
        height: 1fr;
    }

    DataTable > .datatable--header {
        text-style: bold;
        background: $primary-background;
        color: $text;
    }

    DataTable > .datatable--cursor {
        background: $accent;
        color: $text;
    }
    """

    BINDINGS = [
        Binding("question_mark", "help", "Help (?)"),
        Binding("slash", "search", "Search (/)"),
        Binding("f", "toggle_filter", "Filter (f)"),
        Binding("n", "next_match", "Next (n)", show=False),
        Binding("N", "prev_match", "Prev (N)", show=False),
        Binding("g", "go_first", "First (g)", show=False),
        Binding("G", "go_last", "Last (G)", show=False),
        Binding("F", "toggle_follow", "Follow live (F)"),
        Binding("t", "jump_timestamp", "Go to time (t)"),
        Binding("m", "bookmark", "Bookmark (m)", show=False),
        Binding("apostrophe", "next_bookmark", "Next bookmark (')", show=False),
        Binding("y", "copy_entry", "Copy (y)", show=False),
        Binding("e", "export", "Export (e)", show=False),
        Binding("c", "clear_filters", "Clear filters (c)", show=False),
        Binding("ctrl+r", "toggle_regex", "Toggle Regex (Ctrl+R)", show=False),
        Binding("o", "open_files", "Open file (o)"),
        Binding("right_square_bracket", "next_file", "Next file (])", show=False),
        Binding("left_square_bracket", "prev_file", "Prev file ([)", show=False),
        Binding("escape", "escape", "Close panel / stop follow", show=False),
        Binding("Q", "quit_or_unfollow", "Quit (Q)"),
    ]

    # Reactive state
    entry_count = reactive(0)
    filtered_count = reactive(0)
    current_position = reactive(0)
    is_loading = reactive(True)
    search_query = reactive("")
    is_regex = reactive(False)

    def __init__(self, filepath: str, files: Optional[list[str]] = None) -> None:
        super().__init__()
        # ``source_path`` is what the user opened (may be a .gz); ``filepath`` is
        # the actual readable file the indexer/reads use. For a plain .log they
        # are the same; for a .gz we decompress to a temp file (see
        # ``_resolve_readable``) and point ``filepath`` at that.
        self.source_path = os.path.abspath(filepath)
        self.filepath = self.source_path
        self.filename = os.path.basename(self.source_path)
        self.file_size_str = _fmt_size(os.path.getsize(self.source_path))
        # Cache of source .gz -> decompressed temp file, and temp files to clean.
        self._readable_cache: dict[str, str] = {}
        self._temp_files: list[str] = []
        # All log files we can switch between (the folder's *.log / *.gz files).
        self.files = [os.path.abspath(f) for f in (files or [filepath])]
        if self.source_path not in self.files:
            self.files.insert(0, self.source_path)
        self.file_index = self.files.index(self.source_path)
        self.all_entries: list[LogEntry] = []
        self.filtered_entries: list[LogEntry] = []
        self.search_matches: list[int] = []  # indices into filtered_entries
        self.search_match_set: set[int] = set()  # indices into filtered_entries
        self.current_match_idx: int = -1
        self.bookmarks: set[int] = set()  # entry indices
        self._pending_cursor_row: Optional[int] = None
        self._populating: bool = False
        # Live "follow" mode state.
        self.follow_mode: bool = False
        self._tail_offset: int = 0      # byte offset to resume scanning from
        self._tail_index: int = 0       # next entry index
        self._tail_line: int = 1        # line number at _tail_offset
        self.SUB_TITLE = f"{self.filename} ({self.file_size_str})"

    def compose(self) -> ComposeResult:
        yield Header()

        with Container(id="loading-container"):
            yield Static("Loading log file...", id="loading-label")
            yield ProgressBar(id="loading-progress", total=100, show_eta=False)
            yield Static("", id="loading-stats")

        with Horizontal(id="main-container"):
            table = LogDataTable(id="log-table", cursor_type="row", zebra_stripes=True)
            table.display = False
            yield table
            yield FilterPanel(id="filter-panel")

        with Horizontal(id="search-bar"):
            yield Static("/", id="search-prompt")
            yield Input(placeholder="Type to search, Enter to run...", id="search-input")
            yield Static("MODE: TEXT", id="regex-label")
            yield Static("", id="search-info")

        yield Static("", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#log-table", DataTable)
        # Fixed widths for the metadata columns keep the layout stable as rows
        # stream in; only the last column flexes to fill the terminal width.
        table.add_column("#", width=7)
        table.add_column("Timestamp", width=12)
        table.add_column("Status", width=9)
        table.add_column("RC", width=8)
        table.add_column("Lifespan", width=8)
        table.add_column("TxnMgr", width=18)
        table.add_column("ApiName", width=20)
        # Poll the file for appended entries so live logs show up automatically.
        # Set once here (survives file switches); _poll_file no-ops while loading.
        self.set_interval(1.0, self._poll_file)
        self._load_entries()

    @work(thread=True)
    def _load_entries(self) -> None:
        """Load log entries in a background thread using mmap-based indexer."""
        # A .gz source is decompressed to a temp file first (mmap needs a real,
        # uncompressed file). This runs in the worker so the UI stays responsive.
        try:
            self.filepath = self._resolve_readable(self.source_path)
        except OSError as exc:
            self.call_from_thread(self._loading_failed, f"Could not read {self.filename}: {exc}")
            return

        self.call_from_thread(self._update_loading_label, "Indexing log entries...")

        def on_progress(bytes_done: int, total: int) -> None:
            pct = min(int((bytes_done / max(total, 1)) * 100), 100)
            self.call_from_thread(self._update_progress, pct)

        entries = index_entries(self.filepath, progress_callback=on_progress)

        self.all_entries = entries
        self.filtered_entries = list(entries)
        self.entry_count = len(entries)
        self.filtered_count = len(entries)

        self.call_from_thread(self._finish_loading)

    def _resolve_readable(self, source: str) -> str:
        """Return a real, uncompressed file path for ``source``.

        Plain files are returned unchanged. A ``.gz`` file is decompressed once
        into a temp file (cached, so switching back is instant) and that temp
        path is returned. Raises OSError on read/decompress failure.
        """
        if not source.lower().endswith(".gz"):
            return source
        cached = self._readable_cache.get(source)
        if cached and os.path.exists(cached):
            return cached
        self.call_from_thread(
            self._update_loading_label, f"Decompressing {os.path.basename(source)}..."
        )
        fd, tmp = tempfile.mkstemp(prefix="logviewer-", suffix=".log")
        try:
            with gzip.open(source, "rb") as fin, os.fdopen(fd, "wb") as fout:
                shutil.copyfileobj(fin, fout, length=1024 * 1024)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._readable_cache[source] = tmp
        self._temp_files.append(tmp)
        return tmp

    def _loading_failed(self, message: str) -> None:
        self.is_loading = False
        try:
            self.query_one("#loading-label", Static).update(message)
        except NoMatches:
            pass
        self.notify(message, severity="error")

    def on_unmount(self) -> None:
        """Remove any temp files created while decompressing .gz sources."""
        for tmp in self._temp_files:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _update_loading_label(self, text: str) -> None:
        try:
            self.query_one("#loading-label", Static).update(text)
        except NoMatches:
            pass

    def _update_progress(self, pct: int) -> None:
        try:
            self.query_one("#loading-progress", ProgressBar).update(progress=pct)
            self.query_one("#loading-stats", Static).update(f"{pct}% indexed...")
        except NoMatches:
            pass

    def _finish_loading(self) -> None:
        self.is_loading = False
        try:
            self.query_one("#loading-container", Container).display = False
        except NoMatches:
            pass

        table = self.query_one("#log-table", DataTable)
        table.display = True
        self._init_tail_state()
        self._populate_table()
        self._update_status()

    def _init_tail_state(self) -> None:
        """Set the resume point for incremental indexing after the full load."""
        if self.all_entries:
            last = self.all_entries[-1]
            self._tail_offset = last.byte_offset + last.byte_length
            body = read_entry_body(self.filepath, last)
            self._tail_line = last.line_number + body.count("\n")
        else:
            self._tail_offset = 0
            self._tail_line = 1
        self._tail_index = len(self.all_entries)

    # Width of the RC column's content area (must match the add_column width).
    _RC_COL_WIDTH = 8

    @classmethod
    def _short_rc(cls, rc: Optional[str]) -> str:
        """Compact response code for the table, e.g. 'BIG.rc.00BR' -> '00BR'.

        If the value still doesn't fit the column, truncate with an ellipsis so
        it's clear the displayed code is incomplete.
        """
        if not rc:
            return "--"
        tail = rc.rsplit(".", 1)[-1]
        if len(tail) > cls._RC_COL_WIDTH:
            return tail[: cls._RC_COL_WIDTH - 1] + "…"
        return tail

    def _make_row(self, entry: LogEntry):
        """Build the (cells, row_key) tuple for one entry."""
        style = TYPE_STYLES.get(entry.log_type, "white")
        is_bookmarked = entry.index in self.bookmarks
        is_matched = entry.index in self.search_match_set
        bookmark_marker = ">> " if is_bookmarked else ""
        row_style = f"{style} bold reverse" if is_matched else style
        rc_text = self._short_rc(entry.rc)
        rc_style = "bold red" if entry.rc else row_style
        cells = [
            Text(f"{bookmark_marker}{entry.index}", style=row_style),
            Text(entry.timestamp[11:] if len(entry.timestamp) > 11 else entry.timestamp, style=row_style),
            Text(entry.log_type.upper(), style=row_style),
            Text(rc_text, style=rc_style),
            Text(entry.lifespan or "--", style=row_style),
            Text(entry.txn_manager or "--", style="bold cyan" if entry.txn_manager else row_style),
            Text(entry.api_name or "--", style="bold white" if entry.api_name else row_style),
        ]
        return cells, str(entry.index)

    @work(exclusive=True)
    async def _populate_table(self) -> None:
        """Fill the DataTable with current filtered entries in batches."""
        table = self.query_one("#log-table", DataTable)
        self._populating = True
        table.clear()

        batch_size = 1000
        row_batch = []

        for entry in self.filtered_entries:
            row_batch.append(self._make_row(entry))

            if len(row_batch) >= batch_size:
                for r, key in row_batch:
                    table.add_row(*r, key=key)
                row_batch.clear()
                await asyncio.sleep(0.001)

        if row_batch:
            for r, key in row_batch:
                table.add_row(*r, key=key)

        self._populating = False
        self.filtered_count = len(self.filtered_entries)
        # Stretch after the next refresh, once content widths have been measured.
        self.call_after_refresh(self._stretch_last_column)

        # Apply any cursor move that was requested while the table was filling.
        if self._pending_cursor_row is not None and table.row_count > 0:
            target = min(self._pending_cursor_row, table.row_count - 1)
            table.move_cursor(row=target)
            self._pending_cursor_row = None

        self._update_status()

    def _update_status(self) -> None:
        """Update the status bar."""
        parts = [f"{self.filtered_count:,}/{self.entry_count:,} entries"]

        if self.follow_mode:
            parts.append("LIVE: following (F)")

        if self.search_query:
            mode = "regex" if self.is_regex else "text"
            parts.append(
                f'Search: "{self.search_query}" ({mode}) -- '
                f"{len(self.search_matches)} matches"
            )

        # Active filters summary
        filter_parts = self._get_active_filter_summary()
        if filter_parts:
            parts.append(f"Filters: {filter_parts}")

        try:
            # Current cursor position
            table = self.query_one("#log-table", DataTable)
            if table.row_count > 0:
                cursor_row = table.cursor_row
                parts.insert(0, f"Row {cursor_row + 1}/{table.row_count}")

            self.query_one("#status-bar", Static).update("  |  ".join(parts))
        except NoMatches:
            pass

    def _get_active_filter_summary(self) -> str:
        """Get a summary string of active filters."""
        parts = []
        try:
            # Type filters
            disabled_types = []
            for lt in ["info", "commit", "abort", "warn", "error", "exception"]:
                cb = self.query_one(f"#filter-{lt}", Checkbox)
                if not cb.value:
                    disabled_types.append(lt)
            if disabled_types:
                parts.append(f"hiding: {','.join(disabled_types)}")

            for fid, label in (("filter-api", "api"), ("filter-txnid", "txnid")):
                val = self.query_one(f"#{fid}", Input).value.strip()
                if val:
                    parts.append(f"{label}~{val}")

            # Time filters
            time_from = self.query_one("#filter-time-from", Input).value
            time_to = self.query_one("#filter-time-to", Input).value
            if time_from:
                parts.append(f"from:{time_from}")
            if time_to:
                parts.append(f"to:{time_to}")
        except NoMatches:
            pass

        return ", ".join(parts)

    def _apply_filters(self) -> None:
        """Apply all active filters to the entry list."""
        if self.is_loading:
            return

        predicate = self._current_filter_predicate()
        self.filtered_entries = [e for e in self.all_entries if predicate(e)]
        # Search highlights matching rows in place (it does not hide non-matches),
        # so recompute which visible rows are matches after filtering.
        self._recompute_search_rows()
        self._populate_table()

        self._update_status()

    def _recompute_search_rows(self) -> None:
        """Map matched entries onto their row positions in the current view."""
        self.search_matches = [
            i for i, e in enumerate(self.filtered_entries)
            if e.index in self.search_match_set
        ]
        if self.search_matches:
            if not (0 <= self.current_match_idx < len(self.search_matches)):
                self.current_match_idx = 0
        else:
            self.current_match_idx = -1

    # ─── Live follow (tail -f) ────────────────────────────────────────────

    def _current_filter_predicate(self):
        """Build a single-entry filter predicate from the current panel values."""
        enabled_types = {"info", "commit", "abort", "warn", "error", "exception"}
        api = txnid = time_from = time_to = ""
        try:
            enabled_types = {
                lt for lt in ["info", "commit", "abort", "warn", "error", "exception"]
                if self.query_one(f"#filter-{lt}", Checkbox).value
            }
            api = self.query_one("#filter-api", Input).value.strip().lower()
            txnid = self.query_one("#filter-txnid", Input).value.strip().lower()
            time_from = self.query_one("#filter-time-from", Input).value.strip()
            time_to = self.query_one("#filter-time-to", Input).value.strip()
        except NoMatches:
            pass
        all_types = len(enabled_types) >= 6

        def predicate(e: LogEntry) -> bool:
            if not all_types and e.log_type not in enabled_types:
                return False
            if api and api not in (e.api_name or "").lower():
                return False
            if txnid and txnid not in (e.txn_id or "").lower():
                return False
            if time_from or time_to:
                ts = e.timestamp[11:19] if len(e.timestamp) > 18 else ""
                if time_from and ts < time_from:
                    return False
                if time_to and ts > time_to:
                    return False
            return True

        return predicate

    def _entry_matches_search(self, entry: LogEntry) -> bool:
        """Test a single entry's body against the active search query."""
        if not self.search_query:
            return False
        body = read_entry_body(self.filepath, entry)
        try:
            if self.is_regex:
                return re.search(self.search_query, body, re.IGNORECASE) is not None
            return self.search_query.lower() in body.lower()
        except re.error:
            return False

    def _poll_file(self) -> None:
        """Pick up entries appended since the last poll and add them live."""
        if self.is_loading or self._populating:
            return
        try:
            size = os.path.getsize(self.filepath)
        except OSError:
            return
        if size <= self._tail_offset:
            return

        try:
            new_entries, next_off, next_idx, next_line = index_incremental(
                self.filepath, self._tail_offset, self._tail_index, self._tail_line
            )
        except Exception:
            return

        self._tail_offset = next_off
        self._tail_index = next_idx
        self._tail_line = next_line
        if not new_entries:
            return

        self.all_entries.extend(new_entries)
        self.entry_count = len(self.all_entries)

        predicate = self._current_filter_predicate()
        search_active = bool(self.search_query)
        table = self.query_one("#log-table", DataTable)
        added = 0
        for e in new_entries:
            if search_active and self._entry_matches_search(e):
                self.search_match_set.add(e.index)
            if predicate(e):
                self.filtered_entries.append(e)
                cells, key = self._make_row(e)
                table.add_row(*cells, key=key)
                if e.index in self.search_match_set:
                    self.search_matches.append(len(self.filtered_entries) - 1)
                added += 1

        if added:
            self.filtered_count = len(self.filtered_entries)
            self.call_after_refresh(self._stretch_last_column)
            if self.follow_mode:
                table.move_cursor(row=table.row_count - 1)
                table.scroll_end(animate=False)

        self._update_status()

    def _set_follow(self, on: bool) -> None:
        self.follow_mode = on
        if on:
            table = self.query_one("#log-table", DataTable)
            if table.row_count > 0:
                table.move_cursor(row=table.row_count - 1)
                table.scroll_end(animate=False)
        self._update_status()

    def action_toggle_follow(self) -> None:
        self._set_follow(not self.follow_mode)
        self.notify(
            "Live follow ON — new entries auto-scroll into view"
            if self.follow_mode else "Live follow OFF"
        )

    def action_escape(self) -> None:
        """Esc: close the filter panel if open, else leave follow mode."""
        panel = self.query_one("#filter-panel", FilterPanel)
        if panel.has_class("visible"):
            panel.remove_class("visible")
            self.query_one("#log-table", DataTable).focus()
            return
        if self.follow_mode:
            self._set_follow(False)
            self.notify("Live follow OFF")

    def action_quit_or_unfollow(self) -> None:
        """Q: stop following first; quit only when not following."""
        if self.follow_mode:
            self._set_follow(False)
            self.notify("Live follow OFF — press Q again to quit")
        else:
            self.exit()

    # ─── File switching ───────────────────────────────────────────────────

    def action_open_files(self) -> None:
        if len(self.files) <= 1:
            self.notify("No other log files in this folder", severity="warning")
            return

        def on_pick(path: Optional[str]) -> None:
            if path:
                self._switch_file(path)

        self.push_screen(FilePickerScreen(self.files, self.source_path), callback=on_pick)

    def action_next_file(self) -> None:
        if len(self.files) > 1:
            self._switch_file(self.files[(self.file_index + 1) % len(self.files)])

    def action_prev_file(self) -> None:
        if len(self.files) > 1:
            self._switch_file(self.files[(self.file_index - 1) % len(self.files)])

    def _switch_file(self, path: str) -> None:
        """Load a different log file, resetting all per-file state."""
        path = os.path.abspath(path)
        if path == self.source_path or not os.path.exists(path):
            return

        # ``filepath`` is resolved (decompressed if needed) in the load worker.
        self.source_path = path
        self.filepath = path
        self.filename = os.path.basename(path)
        self.file_size_str = _fmt_size(os.path.getsize(path))
        if path in self.files:
            self.file_index = self.files.index(path)
        self.sub_title = f"{self.filename} ({self.file_size_str})"

        # Reset per-file state.
        self.all_entries = []
        self.filtered_entries = []
        self.search_query = ""
        self.search_matches = []
        self.search_match_set = set()
        self.current_match_idx = -1
        self.bookmarks = set()
        self._set_follow(False)
        self._tail_offset = 0
        self._tail_index = 0
        self._tail_line = 1

        try:
            self.query_one("#search-info", Static).update("")
            search_bar = self.query_one("#search-bar", Horizontal)
            search_bar.remove_class("visible")
        except NoMatches:
            pass

        table = self.query_one("#log-table", DataTable)
        table.clear()
        table.display = False
        self.query_one("#loading-container", Container).display = True
        self.query_one("#loading-label", Static).update(f"Loading {self.filename}...")
        self.is_loading = True
        self.notify(f"Opening {self.filename}")
        self._load_entries()

    def _stretch_last_column(self, table_width: Optional[int] = None) -> None:
        """Grow the last column (ApiName) so the table fills the full terminal width."""
        try:
            table = self.query_one("#log-table", DataTable)
        except NoMatches:
            return
        cols = list(table.ordered_columns)
        if not cols:
            return
        total = table_width if table_width is not None else table.size.width
        if total <= 0:
            # Layout not ready yet; try again on the next refresh.
            self.call_after_refresh(self._stretch_last_column)
            return
        last_col = cols[-1]
        # Reset to auto so its own render width doesn't inflate the "used" total
        # before we recompute against every other column's measured width.
        last_col.auto_width = True
        pad = table.cell_padding * 2
        used = sum(col.get_render_width(table) for col in cols[:-1])
        used += table._row_label_column_width
        # Leave a column for a possible vertical scrollbar.
        avail_content = total - used - pad - 1
        last_col.auto_width = False
        last_col.width = max(12, avail_content)
        table._require_update_dimensions = True
        table.refresh()

    # ─── Key actions ──────────────────────────────────────────────────────

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_search(self) -> None:
        search_bar = self.query_one("#search-bar", Horizontal)
        search_bar.toggle_class("visible")
        if search_bar.has_class("visible"):
            search_input = self.query_one("#search-input", Input)
            self.call_after_refresh(search_input.focus)
        else:
            self.search_query = ""
            self.search_matches = []
            self.search_match_set = set()
            self.current_match_idx = -1
            try:
                self.query_one("#search-info", Static).update("")
            except NoMatches:
                pass
            self._populate_table()  # Refresh table without search highlighting

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-input":
            self._do_search(event.value)
        elif event.input.id and event.input.id.startswith("filter-"):
            self._apply_filters()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id and event.checkbox.id.startswith("filter-"):
            self._apply_filters()

    def _do_search(self, query: str, update_table: bool = True) -> None:
        """Search the full body text of every entry (via mmap) and highlight matches.

        Matching rows stay highlighted in place; n / N jump between them.
        """
        query = query.strip()
        if not query:
            self.search_query = ""
            self.search_matches = []
            self.search_match_set = set()
            self.current_match_idx = -1
            try:
                self.query_one("#search-info", Static).update("")
            except NoMatches:
                pass
            if update_table:
                self._populate_table()
            self._update_status()
            return

        self.search_query = query

        query_bytes = query.encode('utf-8', errors='ignore')
        is_regex = self.is_regex

        matched_entry_indices = set()
        offsets = [e.byte_offset for e in self.all_entries]

        try:
            with open(self.filepath, 'rb') as fh:
                with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                    if is_regex:
                        regex = re.compile(query_bytes, re.IGNORECASE)
                    else:
                        regex = re.compile(re.escape(query_bytes), re.IGNORECASE)

                    for m in regex.finditer(mm):
                        pos = m.start()
                        idx = bisect.bisect_right(offsets, pos) - 1
                        if idx >= 0:
                            entry = self.all_entries[idx]
                            if entry.byte_offset <= pos < entry.byte_offset + entry.byte_length:
                                matched_entry_indices.add(entry.index)
        except Exception as e:
            self.notify(f"Search error: {e}", severity="error")
            return

        self.search_match_set = matched_entry_indices
        self.current_match_idx = -1
        self._recompute_search_rows()

        # Update search info
        try:
            info = self.query_one("#search-info", Static)
            if self.search_matches:
                info.update(f"Match 1 of {len(self.search_matches)}")
            else:
                info.update("No matches")
        except NoMatches:
            pass

        if update_table:
            # Jump the cursor to the first match once the table has been rebuilt.
            self._pending_cursor_row = self.search_matches[0] if self.search_matches else None
            self._populate_table()

        self._update_status()

    def action_toggle_regex(self) -> None:
        self.is_regex = not self.is_regex
        try:
            label = self.query_one("#regex-label", Static)
            label.update("MODE: REGEX" if self.is_regex else "MODE: TEXT")
        except NoMatches:
            pass
        self.notify(f"Regex search {'enabled' if self.is_regex else 'disabled'}")
        if self.search_query:
            self._do_search(self.search_query)

    def _go_to_match(self, match_idx: int) -> None:
        """Navigate to a specific search match."""
        if not self.search_matches or match_idx < 0:
            return
        match_idx = match_idx % len(self.search_matches)
        self.current_match_idx = match_idx
        row_idx = self.search_matches[match_idx]

        table = self.query_one("#log-table", DataTable)
        if row_idx < table.row_count:
            table.move_cursor(row=row_idx)

        try:
            info = self.query_one("#search-info", Static)
            info.update(f"Match {match_idx + 1} of {len(self.search_matches)}")
        except NoMatches:
            pass
        self._update_status()

    def action_next_match(self) -> None:
        if self.search_matches:
            self._go_to_match(self.current_match_idx + 1)

    def action_prev_match(self) -> None:
        if self.search_matches:
            self._go_to_match(self.current_match_idx - 1)

    def action_toggle_filter(self) -> None:
        panel = self.query_one("#filter-panel", FilterPanel)
        panel.toggle_class("visible")

    def action_clear_filters(self) -> None:
        try:
            for lt in ["info", "commit", "abort", "warn", "error", "exception"]:
                self.query_one(f"#filter-{lt}", Checkbox).value = True
            for fid in ("filter-api", "filter-txnid",
                        "filter-time-from", "filter-time-to"):
                self.query_one(f"#{fid}", Input).value = ""
        except NoMatches:
            pass
        self._apply_filters()
        self.notify("Filters cleared", severity="information")

    def action_go_first(self) -> None:
        table = self.query_one("#log-table", DataTable)
        if table.row_count > 0:
            table.move_cursor(row=0)
        self._update_status()

    def action_go_last(self) -> None:
        table = self.query_one("#log-table", DataTable)
        if table.row_count > 0:
            table.move_cursor(row=table.row_count - 1)
        self._update_status()

    def action_jump_timestamp(self) -> None:
        def on_result(ts_str: str) -> None:
            if not ts_str:
                return
            self._jump_to_timestamp(ts_str)

        self.push_screen(TimestampJumpScreen(), callback=on_result)

    def _jump_to_timestamp(self, ts_str: str) -> None:
        """Jump to the nearest entry at or after the given timestamp."""
        ts_str = ts_str.strip()

        for i, entry in enumerate(self.filtered_entries):
            ts = entry.timestamp
            if ts_str in ts:
                table = self.query_one("#log-table", DataTable)
                table.move_cursor(row=i)
                self._update_status()
                self.notify(f"Jumped to {entry.timestamp}")
                return

        self.notify(f"No entry found matching '{ts_str}'", severity="warning")

    def action_bookmark(self) -> None:
        table = self.query_one("#log-table", DataTable)
        if table.row_count == 0:
            return
        cursor_row = table.cursor_row
        if cursor_row < len(self.filtered_entries):
            entry = self.filtered_entries[cursor_row]
            if entry.index in self.bookmarks:
                self.bookmarks.discard(entry.index)
                self.notify(f"Bookmark removed (#{entry.index})")
            else:
                self.bookmarks.add(entry.index)
                self.notify(f"Bookmarked entry #{entry.index}")
            self._populate_table()
            table.move_cursor(row=cursor_row)

    def action_next_bookmark(self) -> None:
        if not self.bookmarks:
            self.notify("No bookmarks set", severity="warning")
            return

        table = self.query_one("#log-table", DataTable)
        current_row = table.cursor_row

        # Find the next bookmarked row after current
        bookmarked_rows = []
        for i, entry in enumerate(self.filtered_entries):
            if entry.index in self.bookmarks:
                bookmarked_rows.append(i)

        if not bookmarked_rows:
            return

        # Find next bookmark after current position
        for row in bookmarked_rows:
            if row > current_row:
                table.move_cursor(row=row)
                self._update_status()
                return

        # Wrap around to first bookmark
        table.move_cursor(row=bookmarked_rows[0])
        self._update_status()

    @staticmethod
    def _os_clipboard_copy(text: str) -> bool:
        """Try local OS clipboard tools (Wayland/X11/macOS). Returns True on success."""
        import shutil
        import subprocess
        for cmd in (
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
            ["pbcopy"],
        ):
            if shutil.which(cmd[0]):
                try:
                    proc = subprocess.run(cmd, input=text.encode("utf-8"), timeout=5)
                    if proc.returncode == 0:
                        return True
                except Exception:
                    continue
        return False

    def copy_text(self, text: str, label: str = "Copied to clipboard") -> None:
        """Copy text to the system clipboard via every mechanism available.

        OSC 52 covers SSH and most modern terminals; local clipboard tools and
        pyperclip cover the rest.
        """
        if not text:
            return
        try:
            self.copy_to_clipboard(text)  # OSC 52 via the terminal
        except Exception:
            pass
        if not self._os_clipboard_copy(text):
            try:
                import pyperclip
                pyperclip.copy(text)
            except Exception:
                pass
        self.notify(label)

    def action_copy_entry(self) -> None:
        table = self.query_one("#log-table", DataTable)
        if table.row_count == 0:
            return
        cursor_row = table.cursor_row
        if cursor_row < len(self.filtered_entries):
            entry = self.filtered_entries[cursor_row]
            raw = read_entry_body(self.filepath, entry)
            self.copy_text(raw, f"Copied entry #{entry.index} to clipboard")

    def action_export(self) -> None:
        """Export the currently filtered entries to a path chosen by the user."""
        if not self.filtered_entries:
            self.notify("No entries to export", severity="warning")
            return

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        default_name = f"exported_logs_{timestamp}.log"
        default_path = os.path.join(
            os.path.dirname(self.source_path) or ".", default_name
        )
        count = len(self.filtered_entries)

        def on_result(dest: str) -> None:
            if not dest:
                return
            dest = os.path.expanduser(dest.strip())
            if os.path.isdir(dest) or dest.endswith(os.sep):
                dest = os.path.join(dest, default_name)
            try:
                parent = os.path.dirname(dest)
                if parent and not os.path.exists(parent):
                    os.makedirs(parent, exist_ok=True)
                with open(dest, "w", encoding="utf-8") as f:
                    f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
                    f.write('<logger class="org.jpos.util.DailyLogListener">\n')
                    for entry in self.filtered_entries:
                        f.write(read_entry_body(self.filepath, entry))
                        f.write("\n")
                    f.write("</logger>\n")
                self.notify(f"Exported {count:,} entries to {dest}", severity="information")
            except Exception as exc:
                self.notify(f"Export failed: {exc}", severity="error")

        self.push_screen(
            ExportPathScreen(default_path, title=f"Export {count:,} filtered entries"),
            callback=on_result,
        )

    # ─── DataTable events ─────────────────────────────────────────────────

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Open detail view when Enter is pressed on a row."""
        row_idx = event.cursor_row
        if row_idx < len(self.filtered_entries):
            entry = self.filtered_entries[row_idx]
            self.push_screen(DetailScreen(
                entry, self.filepath, export_dir=os.path.dirname(self.source_path) or "."
            ))

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Update status bar when cursor moves."""
        self._update_status()

    def on_key(self, event) -> None:
        """Handle vim-style navigation keys on the main screen."""
        # A modal screen (detail / help / export / timestamp) is on top: let it
        # process its own keys instead of intercepting them here.
        if len(self.screen_stack) > 1:
            return

        focused = self.focused
        if isinstance(focused, Input):
            if event.key == "escape" and focused.id == "search-input":
                # Close search bar and return focus to the table.
                search_bar = self.query_one("#search-bar", Horizontal)
                search_bar.remove_class("visible")
                self.query_one("#log-table", DataTable).focus()
                event.prevent_default()
            return

        table = self.query_one("#log-table", DataTable)

        if event.key == "j":
            if table.row_count > 0:
                table.action_cursor_down()
                event.prevent_default()
        elif event.key == "k":
            if table.row_count > 0:
                table.action_cursor_up()
                event.prevent_default()


# ─── Entry Point ──────────────────────────────────────────────────────────────

def list_log_files(folder: str) -> list[str]:
    """All .log / .log.gz / .gz files directly inside a folder, largest first."""
    files = set()
    for pattern in ("*.log", "*.log.gz", "*.gz"):
        files.update(glob.glob(os.path.join(folder, pattern)))
    ordered = sorted(files, key=lambda f: os.path.getsize(f), reverse=True)
    return [os.path.abspath(f) for f in ordered]


def resolve_target(arg: Optional[str]):
    """Resolve the CLI argument into (filepath_to_open, [all switchable files]).

    - a directory: open the largest .log in it, switch among all in it
    - a file:      open it, switch among the .log files in its folder
    - nothing:     use the current directory
    """
    if arg and os.path.isdir(arg):
        files = list_log_files(arg)
        return (files[0] if files else None), files

    if arg:
        filepath = os.path.abspath(arg)
        folder = os.path.dirname(filepath) or "."
        files = list_log_files(folder)
        if filepath not in files:
            files.insert(0, filepath)
        return filepath, files

    files = list_log_files(".")
    return (files[0] if files else None), files


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    filepath, files = resolve_target(arg)

    if not filepath or not os.path.exists(filepath):
        print("Usage: python log_viewer.py <logfile.log | logfile.log.gz | folder>")
        print("  - pass a .log or .gz file to open it")
        print("  - pass a folder to browse all .log / .gz files inside it")
        print("  - or place a .log file in the current directory.")
        sys.exit(1)

    print(f"Opening: {filepath} ({_fmt_size(os.path.getsize(filepath))})")
    if len(files) > 1:
        print(f"  {len(files)} log files in folder — press 'o' to switch, ']' / '[' for next / prev")

    app = LogViewerApp(filepath, files)
    app.run()


if __name__ == "__main__":
    main()
