"""Detect Apex match-boundary screen state from a full frame (bead TesseractApexOCR-0ef).

Match segmentation must come from OBSERVED game state, not a kill-time gap (any gap either shatters
one real game across its kill-lulls or merges two back-to-back games). This module reads the
pre-drop "begin" screens that mark the START of a new match -- they appear BEFORE the game's first
kill, so they timestamp the boundary precisely, unlike the squads-left reset which only confirms a
few seconds in.

Companion to detect_squads.read_squads_left: that reads the language-universal "N SQUADS LEFT" HUD
(present only during active play) and is the ongoing/in-match backbone + non-English fallback. This
module adds the English screen-text boundary markers. The caller combines them:
    squads-left readable            -> IN_MATCH
    begin screen (this module)      -> new match boundary
    neither                         -> UNKNOWN (lobby/loading/dead air; the next begin closes the
                                       prior match)

Like detect_squads, this imports NOTHING from ocr.py (ocr.py is __main__; importing it back
deadlocks at startup). The OCR capability is passed in as a callable.

Text anchors were tuned against real killfeed-model output on captured boundary_frames/ (the model
is killfeed-tuned and mangles large stylized fonts): the dropship's huge "RANKED - DROPZONE" banner
OCRs to garbage, but the center "SQUAD RANK DISTRIBUTION" and the legend-select "NOW SELECTING" /
"DROPPING AT" strips read cleanly. So we anchor on stable substrings of those, mangle-tolerant.
"""
import re

# Fractional (x0, y0, x1, y1) regions, robust to HUD-scale variation between streamers.
_R_CENTER   = (0.28, 0.76, 0.72, 0.93)   # dropship: "SQUAD RANK DISTRIBUTION"
_R_BOTBAND  = (0.00, 0.92, 1.00, 1.00)   # legend-select: "NOW SELECTING" / "WAITING FOR TURN"
_R_TOPLEFT  = (0.00, 0.00, 0.48, 0.11)   # legend-select: "... DROPPING AT: <poi>"
_R_MIDBAN   = (0.20, 0.30, 0.80, 0.60)   # end (best-effort): "YOUR SQUAD HAS BEEN ELIMINATED" etc.

# Mangle-tolerant anchors (mirror detect_squads._SQUADS_RE philosophy: match a STABLE core, tolerate
# i/l/1 and o/0 confusions). Validated substrings that survive the killfeed model:
#   "SQUAD RANK DISTRIBUTION" -> "...STRIBUT..."   "NOW SELECTING" -> "...ELECTIN..."/"SELECT"
#   "DROPPING AT"             -> "...ROPPING..."   "WAITING FOR TURN" -> "...AITING..."
_RE_DISTRIB  = re.compile(r"str[il1]but", re.I)          # SQUAD RANK DI[STRIBUT]ION
_RE_SELECT   = re.compile(r"s[e3]l[e3]ct[il1]n", re.I)   # NOW [SELECTIN]G
_RE_DROPPING = re.compile(r"dr[o0]pp[il1]n", re.I)       # [DROPPIN]G AT
_RE_WAITING  = re.compile(r"wa[il1]t[il1]n", re.I)        # [WAITIN]G FOR TURN
# Guard: "DROPZONE" appears in both the (mangled) dropship banner and the (clean) select banner; too
# unstable to anchor on alone, so it is NOT used -- the strips above are the reliable begin signal.

# END screen. Validated against a real captured exemplar (Absolussy 2026-07-31): the post-match
# screen shows a red 'SQUAD ELIMINATED' banner + a faded 'PLACED #N' below it, and the killfeed model
# OCRs the mid region as e.g. 'SQUAD ELIMINATEDPLACED #17' -- so both the banner AND the placement
# integer read cleanly. _RE_ELIM detects the screen; extract_placement() parses the finish.
_RE_ELIM     = re.compile(r"[e3]l[il1]m[il1]nat", re.I)   # SQUAD [ELIMINAT]ED
_RE_CHAMPION = re.compile(r"champ[il1][o0]n", re.I)       # [CHAMPION] banner
# Require "PLAC(E/3)D" WITH the trailing d, not a bare "plac": a bare 'plac' + digit matched POI /
# map text ('R2 Place Rift Exit' -> '2 Place') and fired spurious game_end rows. The real screen
# always shows 'PLACED'. Verified still matches 'SQUAD ELIMINATEDPLACED #17' and 'PLACED #3'.
_RE_PLACED   = re.compile(r"plac[e3]d", re.I)

# Placement integer from 'PLACED #N' / '#N PLACED' (either order; mangle-tolerant on PLACED; tolerates
# a missing '#' and leading zeros). Only trusted when an end screen was detected (gated by the caller).
_RE_PLACEMENT = re.compile(r"plac[e3]d?\s*#?\s*0*(\d{1,2})|#\s*0*(\d{1,2})\s*plac[e3]d?", re.I)


def extract_placement(text):
    """Parse the streamer's finishing placement (1..20) from an end-screen OCR string, else None.
    A BR lobby is 20 squads, so a value outside 1..20 is a misread and rejected. Meaningful only on a
    detected end/placement screen -- the caller gates on that so a stray '#17' elsewhere can't leak in.
    """
    m = _RE_PLACEMENT.search(text or "")
    if not m:
        return None
    n = int(m.group(1) or m.group(2))
    return n if 1 <= n <= 20 else None


def _crop(frame, region):
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = region
    return frame[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]


def read_game_state(frame_bgra, ocr_region):
    """Return (state, confidence, raw) where:
        state ∈ {"begin", "end", "unknown"}
        confidence = count of independent anchors that matched (0..N)
        raw        = the OCR text that drove the decision (for logging/debug)

    ocr_region: callable(bgra_region) -> str  (the pipeline's preprocess+OCR of a crop).

    "begin"  = a pre-drop screen (dropship rank-distribution OR legend-select) -> START of a new
               match; the precise, pre-first-kill boundary.
    "end"    = a squad-eliminated / placement screen (best-effort; corroboration only until C4
               validates it against real exemplars).
    "unknown"= no boundary screen recognised (active play, lobby, loading, or an unreadable frame).
               In-match vs lobby is resolved by the caller via read_squads_left, not here.
    """
    if frame_bgra is None or frame_bgra.size == 0:
        return "unknown", 0, ""

    # --- begin: check the three reliable strips ---
    center = ocr_region(_crop(frame_bgra, _R_CENTER))
    bot    = ocr_region(_crop(frame_bgra, _R_BOTBAND))
    left   = ocr_region(_crop(frame_bgra, _R_TOPLEFT))
    begin_hits = 0
    if _RE_DISTRIB.search(center):                       begin_hits += 1
    if _RE_SELECT.search(bot) or _RE_WAITING.search(bot): begin_hits += 1
    if _RE_DROPPING.search(left):                        begin_hits += 1
    if begin_hits:
        raw = " | ".join(t.strip() for t in (center, bot, left) if t.strip())
        return "begin", begin_hits, raw[:200]

    # --- end (best-effort) ---
    mid = ocr_region(_crop(frame_bgra, _R_MIDBAN))
    end_hits = sum(bool(rx.search(mid)) for rx in (_RE_ELIM, _RE_CHAMPION, _RE_PLACED))
    if end_hits:
        return "end", end_hits, mid.strip()[:200]

    return "unknown", 0, ""
