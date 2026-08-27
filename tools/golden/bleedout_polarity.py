"""Settle the marker's meaning using game mechanics instead of labels.

WHY (bead 6ph). Every attempt to decide whether the red killfeed glyph marks a KILL or a KNOCK has
been scored against `tools/golden/data/vision_reads.jsonl`, and that label set turns out to be unfit
for this specific question:

  * it contradicts ITSELF on 36% of events it saw in 2+ frames, and the contradictions run
    kill -> knock over the life of ONE row, which is physically backwards;
  * its labels track ROW POSITION (top row called 'kill' 67% of the time, lower rows ~35%), i.e. it
    partly inferred the answer from the same ordering heuristic we wanted to test against it.

So the 69.7% / 68.2% figures quoted everywhere measure agreement with a contaminated reference, not
accuracy. This script needs no labels at all.

THE MECHANIC (user-confirmed, and the reason this works): a player who BLEEDS OUT was knocked and
never finished. So for a "[Bleed Out] V" row, the earlier killfeed line "A <glyph?> V" is a KNOCK --
definitionally, with no classifier involved. Reading the glyph off those rows therefore measures what
the glyph MEANS:

    glyph present on rows we know are knocks  -> the glyph marks a KNOCK  (detector is inverted)
    glyph absent  on rows we know are knocks  -> the glyph marks a KILL   (detector is correct)

Compare against the base rate of glyph presence over all combat rows in the same window; a result
that just reproduces the base rate is not evidence either way.

    python tools/golden/bleedout_polarity.py --since 2026-08-01
"""
import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime
from difflib import SequenceMatcher

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
os.chdir(_REPO)

DB = os.path.join(_REPO, "killfeed.db")
LOOKBACK_MIN, LOOKBACK_MAX = 2.0, 120.0   # bleed-out timer is ~30s; allow slack for OCR lag
NAME_SIM = 0.70
_NON = re.compile(r"[^a-z0-9]")
_BO = re.compile(r"\[?\s*bleed\s*out\s*\]?", re.I)


def norm(s):
    return _NON.sub("", (s or "").lower())


def sim(a, b):
    return SequenceMatcher(None, a, b).ratio()


def ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def bleedout_names(raw):
    """(knocker, bled_out) from 'knocker [Bleed Out] victim'."""
    parts = _BO.split(raw or "", maxsplit=1)
    if len(parts) != 2:
        return None, None
    return norm(parts[0]), norm(parts[1])


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", default="2026-08-01")
    ap.add_argument("--db", default=DB)
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, streamer, timestamp, event_type, attacker, victim, raw_text "
        "FROM events WHERE timestamp >= ? AND event_type IN ('Kill','Knock','BleedOut') "
        "ORDER BY timestamp", (args.since,)).fetchall()
    conn.close()

    combat, bleed = [], []
    for r in rows:
        if r["event_type"] == "BleedOut":
            bleed.append(r)
        else:
            combat.append(r)

    by_streamer = {}
    for r in combat:
        by_streamer.setdefault(r["streamer"], []).append(r)

    base_marker = sum(1 for r in combat if "<kill_icon>" in (r["raw_text"] or "").lower())
    print(f"window            : {args.since} -> now")
    print(f"combat rows       : {len(combat)}")
    print(f"bleed-out rows    : {len(bleed)}")
    print(f"BASE RATE of the red glyph over all combat rows: "
          f"{base_marker}/{len(combat)} = {100*base_marker/max(len(combat),1):.1f}%")

    hits, marker_hits, seen = [], 0, set()
    for b in bleed:
        kn, vic = bleedout_names(b["raw_text"])
        bt = ts(b["timestamp"])
        if not kn or not vic or bt is None:
            continue
        best, best_s = None, 0.0
        for r in by_streamer.get(b["streamer"], []):
            rt = ts(r["timestamp"])
            if rt is None:
                continue
            dt = (bt - rt).total_seconds()
            if not (LOOKBACK_MIN <= dt <= LOOKBACK_MAX):
                continue
            s = min(sim(norm(r["attacker"]), kn), sim(norm(r["victim"] or ""), vic))
            if s >= NAME_SIM and s > best_s:
                best, best_s = r, s
        if best is not None and best["id"] not in seen:
            seen.add(best["id"])
            has = "<kill_icon>" in (best["raw_text"] or "").lower()
            marker_hits += has
            hits.append((b, best, best_s, has))

    print(f"\nrows PROVEN to be knocks (a matching bleed-out follows): {len(hits)}")
    if not hits:
        print("  none matched -- widen --since, or check bleed-out name parsing.")
        return 0
    pct = 100 * marker_hits / len(hits)
    print(f"  of those, carrying the red glyph: {marker_hits}/{len(hits)} = {pct:.1f}%")
    print(f"  base rate for comparison        : {100*base_marker/max(len(combat),1):.1f}%")
    print()
    if pct > 100 * base_marker / max(len(combat), 1) + 10:
        print("  => the glyph is ENRICHED on known knocks: it marks a KNOCK, detector is INVERTED.")
    elif pct < 100 * base_marker / max(len(combat), 1) - 10:
        print("  => the glyph is DEPLETED on known knocks: it marks a KILL, detector is CORRECT.")
    else:
        print("  => indistinguishable from the base rate: this test does not discriminate here.")

    print("\nexamples (knock row -> its bleed-out):")
    for b, r, s, has in hits[:12]:
        print(f"   {r['streamer'][:12]:12s} {r['timestamp'][11:]} glyph={'YES' if has else 'no ':3s} "
              f"sim={s:.2f}  {(r['raw_text'] or '')[:44]:44s} -> {(b['raw_text'] or '')[:34]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
