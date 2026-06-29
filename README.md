# jPOS Log Viewer

A high-performance Terminal User Interface (TUI) for navigating, filtering, searching, and live-tailing large jPOS XML log files (DailyLogListener format).

It indexes huge logs in seconds using a memory-mapped scanner (no full load into memory), extracts per-entry metadata (status, response codes, transaction manager, API name, transaction id, lifespan), and renders everything in a fast, full-width terminal table.

---

## Quick Start

### Run from source
```bash
source venv/bin/activate
pip install -r requirements.txt

python log_viewer.py <logfile.log | folder>
```

* **A specific file:** `python log_viewer.py path/to/app.log`
* **A folder:** `python log_viewer.py path/to/logs/` — opens the **largest** `.log` directly inside the folder and lets you switch between all of them (`o`, `]`, `[`). *(Not recursive — only `.log` files directly in the folder.)*
* **No argument:** scans the **current directory** and opens the largest `.log` it finds.

### Run the prebuilt executable
```bash
./dist/log_viewer [logfile.log | folder]
```
The same file / folder / no-argument behavior applies.

---

## Features

* **Fast indexing** — memory-mapped (`mmap`) scanner indexes large logs in seconds without loading them fully into memory.
* **Full-width table** — uses the entire terminal width; the last column flexes to fill remaining space.
* **Rich metadata columns** — entry number, timestamp, status (log level), response code, lifespan, transaction manager, and API name auto-extracted per entry.
* **Response codes for failures** — `RC` column shows the response code on failed (`abort`/`error`/`exception`) transactions, truncated with `…` when too long to fit.
* **Full-text search** — search across the entire file in plain-text or regex mode, with next/previous match navigation.
* **Filtering** — by log level (status checkboxes), API name, transaction id, and time range.
* **Folder browsing** — point it at a folder and switch between all `.log` files in it.
* **Live follow** — `tail -f`-style mode: new entries appended to the file appear automatically and the view auto-scrolls.
* **Detail view** — open any entry full-screen with reflowed/pretty-printed XML and JSON payloads, toggleable to raw, plus in-entry search.
* **Bookmarks** — mark entries and jump between them.
* **Copy & export** — copy an entry to the system clipboard, or export the current entry / all filtered entries to a chosen path.

---

## Keyboard Controls

### Navigation
| Key | Action |
| --- | --- |
| `j` / `k` or `Down` / `Up` | Move down / up |
| `PgDn` / `PgUp` | Page down / up |
| `g` / `G` | Jump to first / last entry |
| `Enter` | Open the selected entry (detail view) |
| `t` | Jump to a timestamp |

### Columns
| Column | Meaning |
| --- | --- |
| `#` | Entry number (`>>` marks a bookmark) |
| `Timestamp` | Entry time |
| `Status` | Log level: INFO / COMMIT / ABORT / WARN / ERROR / EXCEPTION |
| `RC` | Response code on failed (abort/error) transactions (`…` if truncated) |
| `Lifespan` | How long the transaction took |
| `TxnMgr` | jPOS transaction manager |
| `ApiName` | UPI API name |

### Search (full text, across the whole file)
| Key | Action |
| --- | --- |
| `/` | Open search bar (type, then `Enter` to run) |
| `n` / `N` | Next / previous match |
| `Ctrl+R` | Toggle regex / plain-text mode |

### Filter (`f` opens the panel; `Enter` applies, `Esc` closes)
| Field | Purpose |
| --- | --- |
| Status checkboxes | Show / hide each log level |
| API name contains | e.g. `RESPHBT`, `LISTACCOUNT` |
| Transaction ID contains | e.g. `MABSRE8d39...` |
| Time range | From / To as `HH:MM:SS` |
| `c` | Clear all filters |

### Files (open a folder to browse all its `.log` files)
| Key | Action |
| --- | --- |
| `o` | Open the file picker |
| `]` / `[` | Next / previous file in the folder |

### Live Follow (`tail -f` — new entries appear automatically)
| Key | Action |
| --- | --- |
| `F` | Follow: jump to tail and auto-scroll |
| `Esc` | Stop following |
| `Q` | Stop following, or quit if not following |

### Actions
| Key | Action |
| --- | --- |
| `m` | Bookmark / unbookmark current entry |
| `'` | Jump to next bookmark |
| `y` | Copy current entry to clipboard |
| `e` | Export filtered entries to a chosen path |
| `?` | Toggle help overlay |
| `Q` | Quit |

### Detail View (when an entry is open)
| Key | Action |
| --- | --- |
| `r` | Toggle pretty (reflowed XML/JSON) / raw |
| `/`, `n` / `N` | Search within the entry |
| `y` | Copy this entry to clipboard |
| `e` | Export this entry to a chosen path |
| `j` `k` `g` `G` `PgUp` `PgDn` | Scroll |
| `Esc` / `q` | Back to the list |

### Copying Text
| Method | Action |
| --- | --- |
| `y` | Copy the whole current / opened entry to the system clipboard |
| `Shift` + drag | Select text with the terminal, then use the terminal's own copy (e.g. `Ctrl+Shift+C` in Ghostty) |

---

## Live Follow Testing (simulator)

`simulator.py` replays real `<log>...</log>` entries from an existing log into an output file one at a time, so you can test live-follow mode against a file that is actively being written.

```bash
# terminal 1 — start writing a live log
python simulator.py --fresh --retime --interval 0.7

# terminal 2 — open the viewer and press F to follow
python log_viewer.py live_demo.log
```

Useful options: `--src PATH` (source log), `--out PATH` (output, default `live_demo.log`), `--interval SEC`, `--jitter SEC`, `--count N`, `--loop`, `--fresh` (truncate + write fresh header), `--retime` (rewrite each entry's `at="..."` to now).

---

## Building the Executable

The executable is built with `pyinstaller`.

### Prerequisites
```bash
source venv/bin/activate
pip install -r requirements.txt
```

### Build command
```bash
pyinstaller log_viewer.spec --clean
```

The standalone executable is placed in `dist/` as `dist/log_viewer`.

---

## Technical Details
- **Fast indexing:** an optimized `mmap` scanner parses and indexes entries in seconds without loading the whole file into memory; per-entry work is bounded to small head/tail windows so very large entries don't dominate indexing time.
- **Virtualized detail view:** the detail view renders only visible lines, so even multi-thousand-line entries open instantly.
- **Auto-discovery:** detects log metadata such as realms, transaction managers, API names, transaction ids, response codes, and lifespan.
- **Clipboard:** uses OSC 52 with fallbacks to `wl-copy` / `xclip` / `xsel` / `pbcopy` / `pyperclip`.
