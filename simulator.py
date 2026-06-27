#!/usr/bin/env python3
"""Live jPOS log simulator.

Replays real ``<log>...</log>`` entries from an existing jPOS log into an output
file one at a time, with delays, so you can test the viewer's live "follow" (F)
mode against a file that is actively being written.

Typical use (two terminals):

    # terminal 1 — start writing a live log
    python simulator.py --fresh --retime --interval 0.7

    # terminal 2 — open the viewer and press F to follow
    python log_viewer.py live_demo.log

Options:
    --src PATH      Source log to replay (default: largest upi*.log here)
    --out PATH      File to append to (default: live_demo.log)
    --interval SEC  Average delay between entries (default: 1.0)
    --jitter SEC    Random +/- added to each delay (default: 0.5)
    --count N       Stop after N entries (default: 0 = all)
    --loop          Restart from the beginning when the source is exhausted
    --fresh         Truncate the output file and write a fresh logger header
    --retime        Rewrite each entry's at="..." to the current time
"""

import argparse
import glob
import mmap
import os
import random
import re
import sys
import time
from datetime import datetime

# Matches the at="..." attribute inside the opening <log ...> tag only.
_AT_RE = re.compile(rb'(<log\b[^>]*?\bat=")[^"]*(")')


def find_source() -> str | None:
    candidates = sorted(glob.glob("upi*.log"), key=os.path.getsize, reverse=True)
    return candidates[0] if candidates else None


def iter_entries(src: str):
    """Yield each complete <log>...</log> chunk (bytes) from the source file."""
    with open(src, "rb") as f:
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            pos = 0
            while True:
                start = mm.find(b"<log", pos)
                if start == -1:
                    break
                nxt = mm[start + 4: start + 5]
                if nxt not in (b" ", b">", b"/"):
                    pos = start + 4
                    continue
                end = mm.find(b"</log>", start)
                if end == -1:
                    break
                end += 6
                yield bytes(mm[start:end])
                pos = end


def retime(chunk: bytes) -> bytes:
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%f").encode()
    return _AT_RE.sub(lambda m: m.group(1) + now + m.group(2), chunk, count=1)


def main() -> None:
    ap = argparse.ArgumentParser(description="Replay jPOS log entries into a file for live-follow testing.")
    ap.add_argument("--src")
    ap.add_argument("--out", default="live_demo.log")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--jitter", type=float, default=0.5)
    ap.add_argument("--count", type=int, default=0)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--fresh", action="store_true")
    ap.add_argument("--retime", action="store_true")
    args = ap.parse_args()

    src = args.src or find_source()
    if not src or not os.path.exists(src):
        print("No source log found. Pass one with --src PATH", file=sys.stderr)
        sys.exit(1)

    entries = list(iter_entries(src))
    if not entries:
        print(f"No <log> entries found in {src}", file=sys.stderr)
        sys.exit(1)
    print(f"Loaded {len(entries):,} entries from {src}", file=sys.stderr)

    out = open(args.out, "w" if args.fresh else "a", encoding="utf-8")
    if args.fresh:
        out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        out.write('<logger class="org.jpos.util.DailyLogListener">\n')
        out.flush()
    print(f"Appending to {args.out} every ~{args.interval}s "
          f"(jitter +/-{args.jitter}s). Ctrl+C to stop.", file=sys.stderr)

    written = 0
    try:
        while True:
            for chunk in entries:
                if args.retime:
                    chunk = retime(chunk)
                out.write(chunk.decode("utf-8", "ignore"))
                out.write("\n")
                out.flush()
                written += 1
                print(f"  + entry {written}", file=sys.stderr)
                if args.count and written >= args.count:
                    return
                time.sleep(max(0.0, args.interval + random.uniform(-args.jitter, args.jitter)))
            if not args.loop:
                break
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
    finally:
        out.close()
        print(f"Done. Wrote {written:,} entries to {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
