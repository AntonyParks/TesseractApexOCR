"""Offline recall gate for the HUD readers under a preprocessing change (bead: HUD upscale).

WHY THIS EXISTS (2026-08-28). preprocess_for_easyocr's 2x upscale is calibrated for ~14px killfeed
text; the four HUD readers (squads counter, end-screen, begin/lobby game-state, victory banner) read
BANNER-sized text through the same function at 4x the pixels -- measured at 61% of worker wall.
HUD_OCR_SCALE=1 removes that upscale for HUD regions only. But the HUD readers feed match
boundaries -> match segmentation -> ELO, and a FALSE boundary corrupts segmentation retroactively
while a miss is merely recoverable. So nothing deploys until this gate passes:

  - NO loss of true end / spectate / begin / lobby / squads-count / victory detections, and
  - ZERO new detections on frames where scale=2 found nothing (potential false positives --
    each must be eyeballed before being accepted as a genuine improvement).

Corpus: endgame_frames/<streamer>/*.jpg (low-squads burst captures: late-game gameplay + end
screens, the exact frames the _R_MIDBAN gameplay path runs on) and endgame_frames/_recap/*.jpg
(confirmed SUMMARY recap screens). All 1920x1080 BGR; converted to BGRA to match the live path.

    python tools/golden/hud_recall.py --scale 2 --sample 300 --out data/hud_recall_s2.jsonl
    python tools/golden/hud_recall.py --scale 1 --sample 300 --compare data/hud_recall_s2.jsonl

Sampling is seeded and file-name-sorted, so both runs see the SAME frames. Uses the real readers
(detect_game_state / detect_squads) and the real EasyOCR reader -- run while the live stack is up
only for small samples; it competes for the GPU.
"""
import argparse
import glob
import json
import os
import random
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
os.chdir(_REPO)

import cv2                                                        # noqa: E402
from ocr import ocr_with_easyocr, preprocess_for_easyocr          # noqa: E402
from detect_game_state import read_end_screen, read_game_state, read_victory_banner  # noqa: E402
from detect_squads import read_squads_left                        # noqa: E402

BURST_GLOB = os.path.join("endgame_frames", "*", "*.jpg")
RECAP_GLOB = os.path.join("endgame_frames", "_recap", "*.jpg")


def collect_files(sample: int, seed: int):
    burst = sorted(f for f in glob.glob(BURST_GLOB) if os.sep + "_recap" + os.sep not in f)
    recap = sorted(glob.glob(RECAP_GLOB))
    rng = random.Random(seed)
    # Stratified: the burst corpus is biased toward end screens, but its gameplay frames are the
    # _R_MIDBAN path -- keep both strata represented at 2:1.
    n_burst = min(len(burst), max(1, sample * 2 // 3))
    n_recap = min(len(recap), max(1, sample - n_burst))
    return sorted(rng.sample(burst, n_burst) + rng.sample(recap, n_recap))


def read_frame(path):
    im = cv2.imread(path)
    if im is None:
        return None
    return cv2.cvtColor(im, cv2.COLOR_BGR2BGRA)


def probe(frame_bgra, scale: int, readers: set) -> dict:
    """Run the selected HUD readers exactly as the live loop wires them, at the given scale.
    Unselected readers report as undetected -- compare runs must use the same --readers."""
    ocr_region = lambda reg: ocr_with_easyocr(preprocess_for_easyocr(reg, scale=scale)[0])  # noqa: E731
    end_state, end_hits, end_place = None, 0, None
    gs_state, gs_conf = "unknown", 0
    squads, players, won = None, None, False
    if "end" in readers:
        end_state, end_hits, _end_raw, end_place = read_end_screen(frame_bgra, ocr_region)
    if "gs" in readers:
        gs_state, gs_conf, _gs_raw = read_game_state(frame_bgra, ocr_region)
    if "squads" in readers:
        squads, players, _sq_raw = read_squads_left(frame_bgra, ocr_region)
    if "victory" in readers:
        won, _v_raw = read_victory_banner(frame_bgra, ocr_region)
    return {"end": end_state, "end_hits": end_hits, "placement": end_place,
            "gs": gs_state, "gs_conf": gs_conf,
            "squads": squads, "players": players, "victory": bool(won)}


# (field, "detected" predicate) per reader -- detection presence is what the gate protects;
# value changes on both-detected rows are reported separately.
READERS = [
    ("end",      lambda r: r["end"] is not None),
    ("gs",       lambda r: r["gs"] != "unknown"),
    ("squads",   lambda r: r["squads"] is not None),
    ("victory",  lambda r: r["victory"]),
    ("placement", lambda r: r["placement"] is not None),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scale", type=int, default=2, choices=(1, 2),
                    help="preprocess upscale factor to probe (2 = today's behaviour)")
    ap.add_argument("--sample", type=int, default=300,
                    help="frames to probe (seeded, stratified burst:recap 2:1)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", help="write the snapshot here (relative to repo root)")
    ap.add_argument("--compare", help="diff against a previously written snapshot")
    ap.add_argument("--readers", default="end,gs,squads,victory",
                    help="comma list of readers to probe (end,gs,squads,victory); fewer = faster, "
                         "for a reader-focused gate at larger --sample. Compare runs must match.")
    args = ap.parse_args()
    readers = {r.strip() for r in args.readers.split(",") if r.strip()}

    files = collect_files(args.sample, args.seed)
    print(f"probing {len(files)} frames at scale={args.scale} readers={sorted(readers)}", flush=True)

    rows = []
    for i, f in enumerate(files):
        frame = read_frame(f)
        if frame is None:
            print(f"  !! unreadable: {f}")
            continue
        r = probe(frame, args.scale, readers)
        r["file"] = f.replace("\\", "/")
        r["scale"] = args.scale
        rows.append(r)
        if (i + 1) % 25 == 0:
            print(f"  ...{i + 1}/{len(files)}", flush=True)

    det = {name: sum(1 for r in rows if pred(r)) for name, pred in READERS}
    print(f"detections: " + "  ".join(f"{k}={v}" for k, v in det.items()))

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True) + "\n")
        print(f"wrote {args.out}")

    if args.compare:
        with open(args.compare, encoding="utf-8") as f:
            base = {r["file"]: r for r in (json.loads(l) for l in f if l.strip())}
        cur = {r["file"]: r for r in rows}
        common = sorted(set(base) & set(cur))
        if len(common) != len(cur) or len(common) != len(base):
            print(f"  !! frame sets differ: baseline {len(base)}, now {len(cur)}, "
                  f"common {len(common)} -- same --sample/--seed required for a valid gate")
        print(f"\n=== GATE vs {args.compare} ({len(common)} common frames) ===")
        print(f"  {'reader':10s} {'both':>5s} {'LOST':>5s} {'GAINED':>7s} {'value-chg':>10s}")
        lost_total = gained_total = 0
        details = []
        for name, pred in READERS:
            both = lost = gained = chg = 0
            for f in common:
                b, c = pred(base[f]), pred(cur[f])
                if b and c:
                    both += 1
                    key = {"end": "end", "gs": "gs", "squads": "squads",
                           "victory": "victory", "placement": "placement"}[name]
                    if base[f][key] != cur[f][key]:
                        chg += 1
                        details.append(("CHANGED", name, f, base[f][key], cur[f][key]))
                elif b and not c:
                    lost += 1
                    details.append(("LOST", name, f, base[f].get(name), None))
                elif c and not b:
                    gained += 1
                    details.append(("GAINED", name, f, None, cur[f].get(name)))
            lost_total += lost
            gained_total += gained
            print(f"  {name:10s} {both:5d} {lost:5d} {gained:7d} {chg:10d}")
        for kind, name, f, b, c in details[:40]:
            print(f"    {kind:8s} {name:10s} {f}  {b!r} -> {c!r}")
        if len(details) > 40:
            print(f"    ... {len(details) - 40} more")
        print("")
        if lost_total == 0 and gained_total == 0:
            print("GATE: PASS -- no detections lost, none gained.")
            return 0
        if lost_total == 0:
            print(f"GATE: REVIEW -- 0 lost, but {gained_total} GAINED. Each gained detection is a")
            print("potential false boundary (worse than a miss); eyeball those frames before shipping.")
            return 1
        print(f"GATE: FAIL -- {lost_total} detections LOST at the new scale.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
