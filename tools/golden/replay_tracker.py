"""Replay committed golden reads through the REAL event tracker, and snapshot what it emits.

WHY THIS EXISTS (2026-08-26, bead 6ph). The existing golden tools do not touch the tracker at all:
parse_game.py:39, replay_dblog.py:119 and db_regression.py:419 each call parse_killfeed_line
DIRECTLY on a read. None of them import find_recent_match, event_tracker or flush_old_events. So
diffing distinct_eliminations.jsonl after a change to ocr.py's per-frame dispatch is a VACUOUS gate --
it cannot fail, because it never runs the code being changed.

That matters because the planned work restructures the per-line loop (collect the frame's lines,
then dispatch) and adds a same-frame merge guard. The entire blast radius of those changes --
dispatch order, which track a read attaches to, how many tracks exist, read_count, the icon vote --
lives in exactly the code no harness covers.

This replays tools/golden/data/vod_capture/reads.jsonl in (t, ri) order against the real
ocr.find_recent_match / ocr.flush_old_events, driving a synthetic clock from the reads' own video
timestamps so EVENT_WINDOW (6.0s, config.py:354) applies natively, and writes one line per flushed
track. Run it before a change to record a baseline, and after to diff.

    python tools/golden/replay_tracker.py --out data/tracker_baseline.jsonl
    python tools/golden/replay_tracker.py --compare data/tracker_baseline.jsonl

ICON_VOTE_LOG is forced off before the first flush (pattern from scratch/test_icon_vote.py:64) so the
run is quiet and deterministic; the icon vote itself is still computed and recorded.
"""
import argparse
import json
import os
import sys
from collections import defaultdict

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
os.chdir(_REPO)

import ocr                                    # noqa: E402  (path set above)

# Quiet + deterministic: the vote is still computed and stored, just not printed per track.
ocr.ICON_VOTE_LOG = False

DEFAULT_READS = os.path.join("tools", "golden", "data", "vod_capture", "reads.jsonl")


def load_reads(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    # (t, ri) is production's dispatch order: frames in time order, lines top-to-bottom within a frame
    rows.sort(key=lambda r: (r.get("t", 0.0), r.get("ri", 0)))
    return rows


def replay(reads, collect_frames: bool):
    """Drive the real tracker. collect_frames=False reproduces today's per-line dispatch;
    True reproduces the planned collect-then-dispatch, so the two can be diffed."""
    event_tracker = defaultdict(list)
    event_crops = {}
    emitted = []

    def flush(now):
        for tup in ocr.flush_old_events(event_tracker, now, event_crops, "golden"):
            # 7th element is the pair-evidence list (bead 6ph); the snapshot records only its
            # presence, since Signal objects are not JSON and the baseline must stay diffable.
            last_seen, best_text, _crop, crop_filename, icon_vote, read_count = tup[:6]
            emitted.append({"t": round(last_seen, 2), "text": best_text,
                            "icon_vote": icon_vote, "read_count": read_count,
                            "crop": crop_filename})

    def dispatch(now, text, crop):
        canonical = ocr.find_recent_match(text, event_tracker, now)
        event_tracker[canonical].append((now, text))
        prev = event_crops.get(canonical, (None, ""))
        event_crops[canonical] = (None, crop or prev[1])

    by_frame = defaultdict(list)
    for r in reads:
        by_frame[round(r.get("t", 0.0), 2)].append(r)

    for now in sorted(by_frame):
        frame = sorted(by_frame[now], key=lambda r: r.get("ri", 0))
        if collect_frames:
            batch = [(r.get("text") or "", r.get("crop") or "") for r in frame]
            for text, crop in batch:
                dispatch(now, text, crop)
        else:
            for r in frame:
                dispatch(now, r.get("text") or "", r.get("crop") or "")
        flush(now)

    flush(float("inf"))          # drain every remaining track
    return emitted


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--reads", default=DEFAULT_READS)
    ap.add_argument("--out", help="write the snapshot here (relative to repo root)")
    ap.add_argument("--compare", help="diff against a previously written snapshot")
    ap.add_argument("--collect-frames", action="store_true",
                    help="use the planned collect-then-dispatch order instead of per-line")
    args = ap.parse_args()

    reads = load_reads(args.reads)
    emitted = replay(reads, collect_frames=args.collect_frames)
    print(f"reads replayed : {len(reads)}")
    print(f"tracks flushed : {len(emitted)}")
    print(f"total read_count: {sum(e['read_count'] for e in emitted)}")
    votes = {}
    for e in emitted:
        votes[e["icon_vote"]] = votes.get(e["icon_vote"], 0) + 1
    print(f"icon_vote tally : {votes}")

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            for e in emitted:
                f.write(json.dumps(e, sort_keys=True) + "\n")
        print(f"wrote {args.out}")

    if args.compare:
        with open(args.compare, encoding="utf-8") as f:
            base = [json.loads(l) for l in f if l.strip()]
        if base == emitted:
            print(f"\nIDENTICAL to {args.compare} ({len(base)} tracks) -- no tracker-level change")
            return 0
        print(f"\nDIFFERS from {args.compare}: baseline {len(base)} tracks, now {len(emitted)}")
        bt = {(e["t"], e["text"]) for e in base}
        nt = {(e["t"], e["text"]) for e in emitted}
        only_base, only_new = sorted(bt - nt), sorted(nt - bt)
        print(f"  only in baseline: {len(only_base)}   only in new: {len(only_new)}")
        for t, txt in only_base[:8]:
            print(f"    - {t:8.2f}  {txt[:64]}")
        for t, txt in only_new[:8]:
            print(f"    + {t:8.2f}  {txt[:64]}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
