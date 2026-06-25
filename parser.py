import mmap
import re
import os
from typing import Callable, List, Optional

# Bound the per-entry work so huge entries (jPOS transactions can be tens of KB
# each) don't dominate indexing time. The metadata we extract for the table
# (type, txn manager, api name) and the short preview all live near the top of
# an entry, so we only scan a head window instead of the whole body.
HEAD_WINDOW = 16384      # bytes scanned for type / txnmgr / api name
PREVIEW_WINDOW = 2048    # bytes scanned to build the short preview

# Compile every pattern once at import time — searching is the hot path.
_REALM_RE = re.compile(r'realm="([^"]*)"')
_AT_RE = re.compile(r'at="([^"]*)"')
_LIFESPAN_RE = re.compile(r'lifespan="([^"]*)"')
_TYPE_RE = re.compile(rb'<\s*(info|warn|commit|error|exception|abort|debug|trace)\b', re.IGNORECASE)
_TXNMGR_RE = re.compile(rb'\b([\w\-]+-txnmgr-\d+)\b')
_APINAME_RE = re.compile(rb'ApiName\s+([\w\.\-:]+)', re.IGNORECASE)
_API_EQ_RE = re.compile(rb'\bapi=([\w\-]+)')
_API_PATH_RE = re.compile(rb'/upi/([\w\-]+)/')
_TAG_RE = re.compile(rb'<[^>]+>')


class LogEntry:
    def __init__(self, index: int, line_number: int, timestamp: str, realm: str, realm_short: str,
                 log_type: str, lifespan: str, txn_manager: Optional[str], api_name: Optional[str],
                 preview: str, byte_offset: int, byte_length: int):
        self.index = index
        self.line_number = line_number
        self.timestamp = timestamp
        self.realm = realm
        self.realm_short = realm_short
        self.log_type = log_type
        self.lifespan = lifespan
        self.txn_manager = txn_manager
        self.api_name = api_name
        self.preview = preview
        self.byte_offset = byte_offset
        self.byte_length = byte_length


def _build_preview(head: bytes) -> str:
    """Build a short one-line preview from the head bytes of an entry.

    ``head`` starts at the entry's opening ``<log ...>`` tag. We only need the
    first few meaningful lines, so this stays cheap even for large entries.
    """
    gt = head.find(b'>')                       # end of the opening <log ...> tag
    body = head[gt + 1:] if gt != -1 else head
    lines = []
    for raw in body.split(b'\n'):
        line = raw.strip()
        if not line:
            continue
        clean = _TAG_RE.sub(b'', line).strip()  # strip XML-ish tags
        if clean:
            lines.append(clean.decode('utf-8', errors='ignore'))
            if len(lines) >= 3:
                break
    return " | ".join(lines)[:100]


def index_entries(filepath: str, progress_callback: Optional[Callable[[int, int], None]] = None) -> List[LogEntry]:
    entries: List[LogEntry] = []
    file_size = os.path.getsize(filepath)
    if file_size == 0:
        return entries

    with open(filepath, 'rb') as f:
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            find = mm.find        # local references avoid repeated attr lookups
            pos = 0
            index = 0
            line_number = 1
            last_pos = 0

            while True:
                pos = find(b'<log', pos)
                if pos == -1:
                    break

                # Make sure this is a real <log> tag and not <logger> etc.
                next_char = mm[pos + 4: pos + 5]
                if next_char not in (b' ', b'>', b'/'):
                    pos += 4
                    continue

                end_pos = find(b'</log>', pos)
                if end_pos == -1:
                    break
                end_pos += 6  # len('</log>')
                byte_length = end_pos - pos

                # Only materialise a bounded head of the entry for parsing.
                head = mm[pos: pos + (byte_length if byte_length < HEAD_WINDOW else HEAD_WINDOW)]

                # Efficient incremental line counting between entries.
                line_number += mm[last_pos:pos].count(b'\n')
                last_pos = pos

                # Opening <log ...> tag attributes (realm / at / lifespan).
                gt = head.find(b'>')
                tag = head[:gt].decode('utf-8', errors='ignore') if gt != -1 else ""
                realm = timestamp = lifespan = ""
                m = _REALM_RE.search(tag)
                if m:
                    realm = m.group(1)
                m = _AT_RE.search(tag)
                if m:
                    timestamp = m.group(1)
                m = _LIFESPAN_RE.search(tag)
                if m:
                    lifespan = m.group(1)
                realm_short = realm.rsplit('.', 1)[-1] if realm else ""

                # First child tag is the log type (info/warn/commit/error/...).
                m = _TYPE_RE.search(head)
                log_type = m.group(1).decode('utf-8').lower() if m else "info"

                # Txn manager and API name.
                m = _TXNMGR_RE.search(head)
                txn_manager = m.group(1).decode('utf-8', errors='ignore') if m else None

                api_name = None
                m = _APINAME_RE.search(head)
                if m:
                    api_name = m.group(1).decode('utf-8', errors='ignore')
                else:
                    m = _API_EQ_RE.search(head)
                    if m:
                        api_name = m.group(1).decode('utf-8', errors='ignore')
                    else:
                        m = _API_PATH_RE.search(head)
                        if m:
                            api_name = m.group(1).decode('utf-8', errors='ignore')

                preview = _build_preview(head[:PREVIEW_WINDOW])

                entries.append(LogEntry(
                    index=index,
                    line_number=line_number,
                    timestamp=timestamp,
                    realm=realm,
                    realm_short=realm_short,
                    log_type=log_type,
                    lifespan=lifespan,
                    txn_manager=txn_manager,
                    api_name=api_name,
                    preview=preview,
                    byte_offset=pos,
                    byte_length=byte_length,
                ))

                index += 1
                pos = end_pos

                if progress_callback and index % 1000 == 0:
                    progress_callback(end_pos, file_size)

            if progress_callback:
                progress_callback(file_size, file_size)

    return entries


def read_entry_body(filepath: str, entry: LogEntry) -> str:
    with open(filepath, 'rb') as f:
        f.seek(entry.byte_offset)
        data = f.read(entry.byte_length)
        return data.decode('utf-8', errors='ignore')
