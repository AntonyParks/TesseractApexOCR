"""Locate the rank badge in a frame, so downstream tests measure the BADGE and not the HUD.

WHY THIS EXISTS (2026-08-25, bead b7p). Three independent attempts to tell a Predator badge from a
scrims badge all failed, and they failed for the same reason rather than for three different ones:

  * an OCR test for the '#N' rank number scored 50.0% -- it was reading the FPS overlay and the
    SQUADS LEFT counter, because the fixed region is mostly not badge;
  * hand-tuned HSV colour bands topped out at 83.3%, and that figure was in-sample;
  * silver-plus-absent-gold measured "inside the badge" scored 47% PRECISION as a veto, which would
    have wrongly dropped real predators (stryderez, enemyapex, naughty, gild).

The last attempt localised the badge as the largest RED connected component, and its feature ranges
exposed the flaw directly: aspect reached 10.5, fill reached 1.000, circularity reached 1.026. Those
are thin bars and filled rectangles -- HUD furniture, not badges. So every "inside the badge"
measurement was frequently measuring an arbitrary UI element, and no choice of feature could survive
that. Localisation was the broken link, not the features: the per-feature medians DO separate in the
right direction (silver 0.184 scrims vs 0.049 other, aspect 1.225 vs 1.991, fill 0.602 vs 0.464).

WHAT THE BADGE ACTUALLY LOOKS LIKE, from the official tier art (tools/golden/data/badge/ref/
all_badges.png): Bronze through Diamond are DIAMONDS (rotated squares) in brown/grey/gold/teal/blue;
Master and Predator are ornate WINGED CRESTS in purple and red. The scrims badge -- confirmed from a
user-supplied VOD and four channels' saved crops -- is a circular RED DISC with a silver emblem. All
of them are compact, roughly as tall as they are wide, and strongly coloured against a mostly dark
HUD. None of them is a thin bar or a full-width rectangle, which is precisely what the old
red-blob approach kept selecting.

So this scores candidate blobs on badge-SHAPE priors instead of assuming a colour, and returns a box
that later stages can trust. It deliberately does NOT decide the tier -- that stays in rank_gate.

STATUS 2026-08-25: NOT YET WIRED INTO ANYTHING, and not ready to be. Shape discipline is solved --
across 368 saved badge crops the boxes it returns run aspect 0.59-1.88 (median 1.30) and fill
0.36-1.00, with 1 of 226 degenerate, against the old red-blob approach's aspect 0.11-8.00 and 24 of
117 degenerate. So when it finds something, that something is badge-shaped. RECALL IS THE PROBLEM:
it localises 226 of 368 saved crops (61%) and only 4 of 16 full 1080p VOD frames. The badge does not
separate reliably from saturated game-world background by colour alone at full-frame scale.

Ruled out as the cause: viewport letterboxing. All 16 VOD frames report content bounds of
(0, 1920), so the badge is not being displaced by a stream border or overlay.

Most promising next route is template matching against the official tier art already in the repo at
tools/golden/data/badge/ref/all_badges.png, which gives canonical shapes for every tier -- Bronze
through Diamond as diamonds, Master and Predator as winged crests -- and would key on geometry
rather than on a colour assumption that the background can defeat. Note also that the predator badge
and the scrims badge were observed at DIFFERENT heights within the region, so the scrims icon may
not occupy the ranked badge's slot at all; confirm that before assuming one fixed sub-box serves
both.

Leaf module: imports nothing from ocr.py, mirroring detect_squads / rank_gate / stream_profile.
"""
import cv2
import numpy as np

# Same top-right slot rank_gate and detect_ranked already use, kept identical so a box found here
# is directly comparable to their measurements.
BX, BY0, BY1 = 0.88, 0.02, 0.18

# A badge pixel is a strongly COLOURED one. Every tier's frame is saturated -- red/purple/blue/
# teal/gold, and the scrims badge's outer disc is saturated red even though its emblem is pale --
# so saturation alone finds the badge body.
#
# An earlier version also admitted any BRIGHT pixel (v > 140) to catch Silver tier and pale emblems.
# That was a mistake and it cost recall rather than gaining it: the white SQUADS LEFT counter and
# the streamer's FPS overlay are bright too, so the morphological close welded them onto the badge
# and the merged blob then failed the aspect/fill gates. Measured 4 of 16 VOD frames localised with
# the bright term against 15 of 16 without it.
_SAT_MIN, _VAL_MIN = 70, 70

# Shape priors, measured on the confirmed badge set (predator, scrims and sub-Master crops).
_ASPECT_LO, _ASPECT_HI = 0.55, 1.90     # badges are roughly square; HUD bars run 3-10
_FILL_LO = 0.35                          # a diamond fills ~0.5 of its box, a disc ~0.79
_AREA_FRAC_LO, _AREA_FRAC_HI = 0.010, 0.60   # share of the crop a real badge occupies


def crop_region(frame_bgr: np.ndarray) -> np.ndarray:
    h, w = frame_bgr.shape[:2]
    return frame_bgr[int(h * BY0):int(h * BY1), int(w * BX):w]


def _candidate_mask(bgr: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    s, v = hsv[:, :, 1], hsv[:, :, 2]
    m = ((s > _SAT_MIN) & (v > _VAL_MIN)).astype(np.uint8) * 255
    # close small gaps so a badge's emblem and its rim form ONE component rather than several
    return cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))


def locate_badge(frame_bgr: np.ndarray, _region: np.ndarray | None = None):
    """Return (x, y, w, h) of the badge WITHIN the badge crop region, or None.

    Coordinates are relative to crop_region(frame), not the full frame, because every existing
    consumer (rank_gate._band_fracs and friends) already works in crop space.
    """
    region = crop_region(frame_bgr) if _region is None else _region
    if region is None or region.size == 0:
        return None
    H, W = region.shape[:2]
    area_total = float(H * W)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(_candidate_mask(region), 8)
    best, best_score = None, 0.0
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if w < 6 or h < 6:
            continue
        frac = area / area_total
        if not (_AREA_FRAC_LO <= frac <= _AREA_FRAC_HI):
            continue
        aspect = w / max(h, 1)
        if not (_ASPECT_LO <= aspect <= _ASPECT_HI):
            continue
        fill = area / max(w * h, 1)
        if fill < _FILL_LO:
            continue
        # Prefer square, well-filled, and TALL: the badge is the tallest compact thing up here,
        # while HUD text rows are wide and short. Squareness dominates so a big bright panel
        # cannot win on size alone.
        squareness = 1.0 - min(abs(aspect - 1.0), 1.0)
        score = (squareness ** 2) * fill * (h / H)
        if score > best_score:
            best, best_score = (int(x), int(y), int(w), int(h)), score
    return best


def badge_crop(frame_bgr: np.ndarray):
    """Convenience: the badge sub-image itself, or None when no badge-shaped blob is present."""
    region = crop_region(frame_bgr)
    box = locate_badge(frame_bgr, _region=region)
    if box is None:
        return None
    x, y, w, h = box
    return region[y:y + h, x:x + w]
