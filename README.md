# jPOS Log Viewer

A high-performance Terminal User Interface (TUI) for navigating, filtering, and searching large jPOS XML log files (DailyLogListener format).

## Running the Executable

You can run the executable binary directly from the terminal.

### Usage:
```bash
./log_viewer [logfile.log]
```

* **With a specific log file:** Run `./log_viewer path/to/your/logfile.log`.
* **Default behavior:** If no file is specified, the viewer automatically searches the current directory and opens the largest `.log` file it finds.

---

## Keyboard Controls & Shortcuts

The interface is optimized for speed and supports the following keyboard shortcuts:

### 1. Navigation
* `Up` or `k`: Move cursor up
* `Down` or `j`: Move cursor down
* `PgUp` / `PgDn`: Scroll page up / page down
* `g`: Jump to the first entry
* `G`: Jump to the last entry
* `t`: Jump to a specific timestamp

### 2. Views & Details
* `Enter`: Open the full details view for the selected log entry (full screen, styled XML)
* `Escape` or `q`: Close details view / Go back

### 3. Search (Main Dashboard)
* `/`: Open search bar (searches text across all indexed transactions)
* `n` / `N`: Go to next / previous search match
* `Ctrl+R`: Toggle search mode between Plain Text (`MODE: TEXT`) and Regular Expression (`MODE: REGEX`)

### 4. Search (Inside a Log's Detail View)
* `/`: Open search input to search keywords inside the log body
* `n` / `N`: Jump to next / previous keyword match (with active highlighting)
* `Escape`: Close search input & clear highlights (press again to go back)

### 4. Filters
* `f`: Open/close the filters panel (filter by log levels: INFO, WARN, COMMIT, ERROR, EXCEPTION, ABORT, etc.)
* `c`: Clear all active filters

### 5. Bookmarks & Actions
* `m`: Bookmark / unbookmark the selected entry
* `'` (single quote): Jump to the next bookmarked entry
* `y`: Copy the current log entry's raw XML content to system clipboard
* `e`: Export all currently filtered log entries to a new XML file
* `?`: Toggle the on-screen interactive help overlay
* `Q`: Quit the log viewer application

---

## Technical Details
- **Fast Indexing:** Uses an optimized `mmap` scanner to parse and index log entries in seconds without loading the entire log file into memory.
- **Auto-Discovery:** Automatically detects log metadata such as Realms, Transaction Managers, API Names, and Lifespan.
