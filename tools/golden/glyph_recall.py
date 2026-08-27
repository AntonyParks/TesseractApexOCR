"""Measure detect_kill_skull's RECALL on rows game-mechanics prove are knocks, and attribute misses.

WHY (bead 6ph, after the 2026-08-27 polarity flip). The detector's failure mode INVERTED. It emits
the red glyph as <KILL_ICON>; the glyph marks a KNOCK; a line with no glyph types as Kill and Kill is
what feeds ELO. So:

    BEFORE the flip   glyph -> Kill    a detector FALSE POSITIVE manufactured a phantom elimination;
                                       a MISS produced a harmless Knock.
    AFTER  the flip   glyph -> Knock   a detector MISS manufactures a phantom elimination;
                                       a FALSE POSITIVE produces a harmless Knock.

detect_kill_skull was tuned the other way round -- its gates are precision-first ("reject the
kill-leader badge, red UI bars, weapon tints") and it bails to False whenever the gap is unreadable.
That conservatism used to be free. It is now the thing that costs ELO accuracy, so RECALL is the
number that matters and this measures it.

GROUND TRUTH WITHOUT LABELS: a player who bleeds out was knocked and never finished, so for any
"[Bleed Out] V" row the earlier "A <glyph?> V" line is a knock by definition. Those rows MUST show
the glyph. Every one that does not is a miss, and this replays the detector on its crop to report
WHICH gate rejected -- which is what says whether a threshold change could recover it, or whether
the glyph simply is not recoverable in that frame.

    python tools/golden/glyph_recall.py --since 2026-08-20 --limit 400

!! TRUST THE RECALL NUMBER; DO NOT TRUST THE GATE BREAKDOWN.
   The recall figure is read from stored raw_text, i.e. it is what the REAL detector did in
   production, and it is sound. The per-gate attribution below is NOT: production derives the icon
   gap from EasyOCR word boxes, and this tool has no word boxes offline, so it sweeps a fixed
   right-hand slice of the crop instead. That window is much wider than the true gap, which makes
   it both flood-prone and position-skewed.

   Measured proof of the artifact (2026-08-27, 900 general combat crops): this tool reports
   `pass` on only 3.6% of them while production found the glyph on ~33%, and every one of the 22
   `red_flood_bailout` hits was a row production had ALREADY labelled with the glyph. So the
   breakdown mis-attributes; treat it as a hint about which gates are worth investigating, never as
   evidence for a threshold change.

   Before retuning ANY threshold, build a harness that reproduces production's gap derivation
   (EasyOCR word boxes). Note that running a second EasyOCR reader contends with the live capture
   stack for the GPU, so do it while collection is stopped.
"""
import argparse
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from difflib import SequenceMatcher

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
os.chdir(_REPO)

import cv2                                    # noqa: E402
import numpy as np                            # noqa: E402

DB = os.path.join(_REPO, "killfeed.db")
LOOKBACK_MIN, LOOKBACK_MAX = 2.0, 120.0
NAME_SIM = 0.70
_NON = re.compile(r"[^a-z0-9]")
_BO = re.compile(r"\[?\s*bleed\s*out\s*\]?", re.I)


def norm(s):
    return _NON.sub("", (s or "").lower())


def ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def gate_report(color_img, x0, x1):
    """Re-run detect_kill_skull's gates verbatim, returning (passed, reason).

    Mirrors ocr.detect_kill_skull rather than calling it, because the whole point is to learn WHICH
    gate rejected. Kept adjacent to the original so drift is obvious on review.
    """
    if color_img is None:
        return False, "no_crop"
    if color_img.ndim == 3 and color_img.shape[2] == 4:
        color_img = cv2.cvtColor(color_img, cv2.COLOR_BGRA2BGR)
    H, W = color_img.shape[:2]
    x0 = max(0, int(x0) - 3)
    x1 = min(W, int(x1) + 3)
    if x1 - x0 < 6:
        return False, "gap_too_narrow"
    region = color_img[:, x0:x1]
    regW = region.shape[1]
    hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
    red = cv2.inRange(hsv, (0, 120, 80), (9, 255, 255)) | \
          cv2.inRange(hsv, (171, 120, 80), (180, 255, 255))
    orange = cv2.inRange(hsv, (10, 100, 80), (26, 255, 255))
    if cv2.countNonZero(red) > 0.45 * red.size:
        return False, "red_flood_bailout"
    if cv2.countNonZero(red) == 0:
        return False, "no_red_at_all"
    red = cv2.morphologyEx(red, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
    n, _, stats, cents = cv2.connectedComponentsWithStats(red, 8)
    reasons = []
    for i in range(1, n):
        cx, cy, cw, ch, area = stats[i]
        if not (40 <= area <= 450):
            reasons.append("area"); continue
        if not (0.45 <= cw / max(ch, 1) <= 1.8):
            reasons.append("aspect"); continue
        if not (7 <= ch <= 30):
            reasons.append("height"); continue
        if not (0.10 * H <= cents[i][1] <= 0.90 * H):
            reasons.append("vpos"); continue
        fill = area / (cw * ch)
        if not (0.45 <= fill <= 0.92):
            reasons.append("fill"); continue
        posx = (cx + cw / 2) / regW
        if not (0.50 <= posx <= 0.93):
            reasons.append("hpos"); continue
        box_orange = int(cv2.countNonZero(orange[cy:cy + ch, cx:cx + cw]))
        if box_orange > 0.45 * (cw * ch):
            reasons.append("orange_badge"); continue
        pad = 8
        bx0, by0 = max(0, cx - pad), max(0, cy - pad)
        bx1, by1 = min(regW, cx + cw + pad), min(H, cy + ch + pad)
        ctx_hsv = hsv[by0:by1, bx0:bx1]
        n_ctx = (by1 - by0) * (bx1 - bx0)
        sat = cv2.inRange(ctx_hsv, (0, 100, 60), (180, 255, 255))
        other_sat = cv2.countNonZero(sat) - cv2.countNonZero(red[by0:by1, bx0:bx1]) \
            - cv2.countNonZero(orange[by0:by1, bx0:bx1])
        if other_sat > 0.45 * n_ctx:
            reasons.append("ctx_bleed"); continue
        return True, "pass"
    if not reasons:
        return False, "no_component"
    return False, "reject:" + Counter(reasons).most_common(1)[0][0]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", default="2026-08-20")
    ap.add_argument("--limit", type=int, default=400)
    ap.add_argument("--db", default=DB)
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, streamer, timestamp, event_type, attacker, victim, raw_text, crop_filename "
        "FROM events WHERE timestamp >= ? AND event_type IN ('Kill','Knock','BleedOut') "
        "ORDER BY timestamp", (args.since,)).fetchall()
    conn.close()

    combat = [r for r in rows if r["event_type"] != "BleedOut"]
    bleed = [r for r in rows if r["event_type"] == "BleedOut"]
    bys = {}
    for r in combat:
        bys.setdefault(r["streamer"], []).append(r)

    proven, seen = [], set()
    for b in bleed:
        parts = _BO.split(b["raw_text"] or "", maxsplit=1)
        if len(parts) != 2:
            continue
        kn, vic = norm(parts[0]), norm(parts[1])
        bt = ts(b["timestamp"])
        if not kn or not vic or bt is None:
            continue
        best, best_s = None, 0.0
        for r in bys.get(b["streamer"], []):
            rt = ts(r["timestamp"])
            if rt is None:
                continue
            dt = (bt - rt).total_seconds()
            if not (LOOKBACK_MIN <= dt <= LOOKBACK_MAX):
                continue
            s = min(SequenceMatcher(None, norm(r["attacker"]), kn).ratio(),
                    SequenceMatcher(None, norm(r["victim"] or ""), vic).ratio())
            if s >= NAME_SIM and s > best_s:
                best, best_s = r, s
        if best is not None and best["id"] not in seen:
            seen.add(best["id"])
            proven.append(best)

    glyph = sum(1 for r in proven if "<kill_icon>" in (r["raw_text"] or "").lower())
    print(f"rows PROVEN to be knocks (a bleed-out follows) : {len(proven)}")
    print(f"  the OCR text carried the glyph               : {glyph} "
          f"({100*glyph/max(len(proven),1):.1f}%)  <- recall as stored")
    print(f"  MISSES (typed Kill post-flip, so they feed ELO): {len(proven)-glyph}")

    misses = [r for r in proven if "<kill_icon>" not in (r["raw_text"] or "").lower()]
    misses = [r for r in misses if r["crop_filename"]][:args.limit]
    print(f"\nreplaying the detector on {len(misses)} of those misses that still have a crop:")
    tally = Counter()
    for r in misses:
        p = os.path.join("crops", r["streamer"], r["crop_filename"] + "_raw.png")
        if not os.path.exists(p):
            tally["crop_missing"] += 1
            continue
        img = cv2.imread(p, cv2.IMREAD_UNCHANGED)
        if img is None:
            tally["crop_unreadable"] += 1
            continue
        # No word boxes offline; sweep the right-hand region where the glyph sits, which is where
        # detect_kill_skull's own posx gate (0.50-0.93 of the gap) expects it.
        W = img.shape[1]
        ok, why = gate_report(img, int(W * 0.55), W)
        tally[("RECOVERABLE:" + why) if ok else why] += 1
    for k, n in tally.most_common():
        print(f"   {k:28s} {n:5d}  ({100*n/max(len(misses),1):.1f}%)")
    rec = sum(n for k, n in tally.items() if k.startswith("RECOVERABLE"))
    print(f"\n  would be RECOVERED by widening the gap window alone: {rec} "
          f"({100*rec/max(len(misses),1):.1f}% of misses)")
    print("  'no_red_at_all' means the glyph is absent from the pixels -- no threshold recovers it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
