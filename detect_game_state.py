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

# ---------------------------------------------------------------------------
# VICTORY banner (2026-08-10; tuned on burst-frame exemplars of two REAL wins, Gdolphn/Matafe_
# 2026-08-07). The winner's stream shows a huge red 'CHAMPION' strip bottom-center in first
# person for ~5-10s at the winning kill, then the winner's podium, THEN the RP summary -- which
# streamers skip in seconds, which is why summary-based win detection caught ~1 in 20 wins.
# The caller MUST gate this to the endgame window (squads <= ENDGAME_BURST_SQUADS_THRESH): the
# game-start 'champion squad' intro also says CHAMPION but can never coincide with <=3 squads.
_R_VICTORY = (0.28, 0.83, 0.72, 0.99)


def read_victory_banner(frame_bgra, ocr_region):
    """Return (won, raw): won=True when the bottom-center CHAMPION victory strip is present.
    Only meaningful during the endgame (caller gates on low squads-left)."""
    if frame_bgra is None or frame_bgra.size == 0:
        return False, ""
    txt = ocr_region(_crop(frame_bgra, _R_VICTORY))
    if _RE_CHAMPION.search(txt):
        return True, txt.strip()[:200]
    return False, ""


# ---------------------------------------------------------------------------
# LOBBY screen (2026-08-09; tuned on a live in-queue exemplar, Rokuro_uk). Streamers skip the
# post-game RP summary in seconds (often requeueing straight FROM spectate), so game_end rows are
# sparse -- but between games they SIT in the lobby through queue time, so the lobby is the
# reliable "previous game is over" boundary. Detectable anchors:
#   top tab bar   : PLAY | CHALLENGES | PASSES | LEGEND LOCKER | STORE
#   bottom-left   : RANKED/TRIOS box with "Matchmaking..." / "N Players in Queue" when queued
#   bottom-center : READY (idle) / CANCEL (queued) button
# The END screen's tab bar shares PASSES (DEATH RECAP | SUMMARY | EXPERIENCE | PASSES), so lobby
# REQUIRES >=1 hit from the lobby-ONLY tab words (CHALLENGES / LOCKER / STORE) and >=2 hits total.
_R_LOBBY_TOP = (0.20, 0.00, 1.00, 0.07)
_R_LOBBY_BOT = (0.00, 0.76, 0.55, 1.00)
_RE_CHALLENGES = re.compile(r"chall[e3]ng", re.I)                 # [CHALLENG]ES
_RE_LOCKER     = re.compile(r"l[o0]ck[e3]r", re.I)                # LEGEND [LOCKER]
_RE_STORE      = re.compile(r"st[o0]r[e3]", re.I)                 # [STORE]
_RE_READYBTN   = re.compile(r"r[e3]ady|canc[e3]l", re.I)          # READY / CANCEL button
_RE_MATCHMK    = re.compile(r"matchmak|[il1]n\s*qu[e3]u", re.I)   # Matchmaking / N Players in Queue

# ---------------------------------------------------------------------------
# POST-MATCH SUMMARY / EXPERIENCE end screen (bead 0ef, validated 2026-08-04).
# The REAL end-of-game screen is the RP-breakdown summary, not the transient 'SQUAD ELIMINATED'
# banner the earlier _R_MIDBAN detector hunted (which almost never caught anything). Captured
# endgame frames + production-model OCR confirmed this screen reads crisply:
#   tab row      -> 'DEATH RECAP <GUN_ICON> SUMMARY <GUN_ICON> EXPERIENCE <GUN_ICON> PASSES'
#   ranked block -> 'RANKED ... Ranked Points Lost'   (or 'Ranked Points' on a win)
#   bottom bar   -> 'SPACE Proceed <GUN_ICON> TAB Return to Lobby <GUN_ICON> ESc Open Menu'
#   left block   -> 'COMBAT ... Combat RP Total ... Kills ... Assists'
# It appears while the streamer may STILL be spectating (squads counter readable), so the caller runs
# this independently of the squads-read gate. Persistent (until the player proceeds), so a 2-read
# confirm + latch avoids duplicate game_end rows.
_R_TABS   = (0.28, 0.08, 0.72, 0.14)   # DEATH RECAP / SUMMARY / EXPERIENCE / PASSES
_R_RANKED = (0.33, 0.13, 0.60, 0.31)   # RANKED ... Ranked Points (Lost)
_R_BOTBAR = (0.50, 0.95, 1.00, 1.00)   # ... Return to Lobby ... Proceed ... Open Menu
# Placement lives in the RIGHT half of the green 'MATCH SUMMARY' banner strip, which reads
# 'SQUAD PLACED #N  |  TOTAL KILLS WITH SQUAD N' (2026-08-24: measured off captured endgame
# frames). The old region (0.64,0.48,0.95,0.78) pointed at the player-CARD area below the
# banner and OCR'd 'Kills / Assists / Knocks' stats instead -- it returned a placement on
# 0 of 34 sampled recap frames, while this strip returns one on 9 of 34. Starts at x 0.62 to
# stay CLEAR of the RANKED block (x 0.33-0.60), whose 'RANKED#2' text is a rank, not a finish.
_R_PLACE  = (0.62, 0.10, 0.99, 0.26)   # 'SQUAD PLACED #N' on the MATCH SUMMARY banner

# Confirmation anchors (>=2 required). Deliberately EXCLUDES 'Open Menu': that appears on the spectate
# bottom bar too, so counting it would let spectate (which also shows 'Return to Lobby') reach 2 and
# false-fire. 'Open Menu' is used only as a cheap stage-1 gate below, never as a confirmation anchor.
_RE_EXPERIENCE = re.compile(r"[e3]xp[e3]r[il1][e3]nc", re.I)   # EXPERIENCE
_RE_PASSES     = re.compile(r"pass[e3]s", re.I)                # PASSES
_RE_RECAP      = re.compile(r"r[e3]cap", re.I)                 # DEATH RECAP
_RE_RETLOBBY   = re.compile(r"r[e3]turn\s*t[o0]\s*l[o0]bby", re.I)  # Return to Lobby (also on spectate)
_RE_RANKEDPTS  = re.compile(r"rank[e3]d\s*p[o0][il1]nt", re.I) # Ranked Points
_RE_COMBATRP   = re.compile(r"c[o0]mbat\s*rp", re.I)          # Combat RP
_CONFIRM_ANCHORS = (_RE_EXPERIENCE, _RE_PASSES, _RE_RECAP, _RE_RETLOBBY, _RE_RANKEDPTS, _RE_COMBATRP)

# Stage-1 gate (bottom action bar): the post-match summary AND the death-spectate screen both show
# 'Return to Lobby' / 'Open Menu' there; active gameplay does not. Cheap 1-region pre-check so the
# expensive 3-region confirm only runs on post-death frames, not every gameplay frame.
_RE_OPENMENU = re.compile(r"[o0]p[e3]n\s*m[e3]nu", re.I)

# Placement on the summary screen. The banner strip spells it out as 'SQUAD PLACED #N', so the
# PLACED-anchored _RE_PLACEMENT (shared with the transient death banner) is the primary parse.
# _RE_SUMMARY_PLACE below stays as a secondary for the 'Placement <N>' label wording, which the
# 2026-08-24 sample never produced (0 of 256 stored end-screen raws contain the word 'Placement')
# but which costs nothing to keep.
#
# NEVER fall back to a bare '#N' here. That was tried and REVERTED: streams render rank overlays
# ('MASTER #019', TAS.gg) and the summary's own RANKED block reads 'RANKED#2' -- a lone '#N' picks
# up the rank as a finish (Swole -> false #19, Tkaimz -> false #2). Requiring the PLACED keyword is
# what makes this region safe; the 1..20 clamp then rejects RP values and out-of-range misreads.
_RE_SUMMARY_PLACE = re.compile(r"plac[e3]m[e3]nt\s*#?\s*0*(\d{1,2})(?!\d)", re.I)


def _extract_summary_placement(text):
    """Finishing placement (1..20) from the MATCH SUMMARY banner region, else None."""
    n = extract_placement(text)          # 'SQUAD PLACED #N' (primary; keyword-anchored)
    if n is not None:
        return n
    m = _RE_SUMMARY_PLACE.search(text or "")   # 'Placement <N>' label wording (secondary)
    if not m:
        return None
    n = int(m.group(1))
    return n if 1 <= n <= 20 else None


# Spectate/death screen (batch #1): after the streamer dies they watch a teammate. The bottom action
# bar then shows spectate-only controls -- 'Report Player' / 'Next Teammate' -- which the post-match
# SUMMARY bar ('Proceed / Return to Lobby / Open Menu') never has. That lone anchor cleanly separates
# 'streamer is dead-spectating' (kills on screen belong to the spectated game, NOT this streamer) from
# the summary. Used to suppress killfeed logging while dead so a dead streamer's match isn't polluted.
# Anchor on 'Report' alone: it's distinctive to the spectate bar (the SUMMARY bar is only Proceed /
# Return to Lobby / Open Menu) and survives the 'Player'->'Piayer' l/i garble seen in the wild.
_RE_REPORTPLAYER = re.compile(r"r[e3]p[o0]rt", re.I)          # Report [Player]
_RE_NEXTTEAMMATE = re.compile(r"n[e3]xt\s*t[e3]am", re.I)     # Next Teammate


def read_end_screen(frame_bgra, ocr_region):
    """Detect the post-death screens. Returns (state, hits, raw, placement) where:
        state ∈ {'end', 'spectate', None}
        hits/placement meaningful only for 'end' (the post-match SUMMARY/EXPERIENCE screen).

    'end'      the post-match SUMMARY screen (>=2 confirmation anchors); placement 1..20 if readable.
    'spectate' the streamer is DEAD and watching a teammate (bottom bar has 'Report Player'/'Next
               Teammate'). The killfeed on screen is the spectated game's, not this streamer's.
    None       gameplay / lobby (no post-death bottom bar).

    Runs regardless of the squads-read state. Two-stage to bound cost: a cheap bottom-bar pre-check
    gates the rest so active gameplay (no 'Return to Lobby'/'Open Menu') pays only one region.
    """
    if frame_bgra is None or frame_bgra.size == 0:
        return None, 0, "", None
    # Stage 1: bottom action bar -- present on summary AND spectate, absent in gameplay.
    botr = ocr_region(_crop(frame_bgra, _R_BOTBAR))
    if not (_RE_RETLOBBY.search(botr) or _RE_OPENMENU.search(botr)):
        # Stage 3 (2026-08-10): the TRANSIENT mid-screen death banner ('YOUR SQUAD HAS BEEN
        # ELIMINATED' + 'PLACED #N', ~5-8s over the still-running game view -- no bottom bar).
        # Deemed too transient pre-2fps; at the 10s check cadence it now catches ~half of
        # deaths the skippable SUMMARY misses entirely (fast requeuers). BOTH anchors are
        # required: 'ELIMINAT' alone also appears in killfeed-style notifications (top-right,
        # outside the band, but garbled overlays happen) -- the compound requirement plus the
        # centre band makes gameplay false-positives implausible.
        midb = ocr_region(_crop(frame_bgra, _R_MIDBAN))
        if _RE_ELIM.search(midb) and _RE_PLACED.search(midb):
            return "end", 2, ("[banner] " + midb.strip())[:200], extract_placement(midb)
        return None, 0, botr.strip()[:200], None
    # Stage 2: confirm the SUMMARY/RECAP screen BEFORE the spectate branch (order flipped
    # 2026-08-10): the DEATH RECAP screen's bottom bar ALSO shows 'Report Player' (report your
    # killer), so the old spectate-first order classified recaps as spectate and they never
    # yielded a game_end -- one reason end rows were so sparse. A real spectate view lacks the
    # recap tab bar (its top tabs are LIVE|SUMMARY only), so it can't reach 2 confirm anchors
    # and still falls through to the spectate branch below (regression-suite verified).
    tabs = ocr_region(_crop(frame_bgra, _R_TABS))
    rank = ocr_region(_crop(frame_bgra, _R_RANKED))
    blob = " | ".join(t.strip() for t in (tabs, rank, botr) if t.strip())
    hits = sum(bool(rx.search(blob)) for rx in _CONFIRM_ANCHORS)
    if hits < 2:
        if _RE_REPORTPLAYER.search(botr) or _RE_NEXTTEAMMATE.search(botr):
            return "spectate", 0, botr.strip()[:200], None
        return None, hits, blob[:200], None
    placement = _extract_summary_placement(ocr_region(_crop(frame_bgra, _R_PLACE)))
    # A win shows the 'CHAMPIONS' banner on this same summary screen (validated live: 'CHAMPIONS' /
    # '@<name>CHAMPIONS' in the ranked region) -> placement #1. Safe to key on here because we've
    # already confirmed the SUMMARY tabs (EXPERIENCE/PASSES) -- the dropship 'champion of last game'
    # blurb never reaches this branch. This is the ONLY reliable source of the #1 finishes the squads
    # counter and the (often webcam-occluded) placement field both miss.
    if placement is None and _RE_CHAMPION.search(blob):
        placement = 1
    return "end", hits, blob[:200], placement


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
        state ∈ {"begin", "lobby", "unknown"}
        confidence = count of independent anchors that matched (0..N)
        raw        = the OCR text that drove the decision (for logging/debug)

    ocr_region: callable(bgra_region) -> str  (the pipeline's preprocess+OCR of a crop).

    "begin"  = a pre-drop screen (dropship rank-distribution OR legend-select) -> START of a new
               match; the precise, pre-first-kill boundary.
    "lobby"  = the main lobby (tab bar + ready/matchmaking anchors) -> the PREVIOUS game is over;
               the reliable cut when the RP summary was skipped too fast for read_end_screen.
    "unknown"= no boundary screen recognised (active play, loading, or an unreadable frame).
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

    # --- lobby: tab bar (lobby-only words) + ready/cancel/matchmaking corroboration ---
    ltop = ocr_region(_crop(frame_bgra, _R_LOBBY_TOP))
    lbot = ocr_region(_crop(frame_bgra, _R_LOBBY_BOT))
    strong = 0   # words that exist ONLY on the lobby tab bar
    if _RE_CHALLENGES.search(ltop): strong += 1
    if _RE_LOCKER.search(ltop):     strong += 1
    if _RE_STORE.search(ltop):      strong += 1
    weak = 0     # corroborating but reusable elsewhere (queue box also shows during spectate)
    if _RE_READYBTN.search(lbot):   weak += 1
    if _RE_MATCHMK.search(lbot):    weak += 1
    if strong >= 1 and strong + weak >= 2:
        raw = " | ".join(t.strip() for t in (ltop, lbot) if t.strip())
        return "lobby", strong + weak, raw[:200]

    # End detection moved to read_end_screen (2026-08-04): the real end screen is the post-match
    # SUMMARY/EXPERIENCE screen (validated anchors), not the transient banner the old _R_MIDBAN /
    # _RE_ELIM path hunted -- and it must run even when the squads counter is readable (spectate),
    # so the caller invokes read_end_screen independently rather than through this squads-gated path.
    return "unknown", 0, ""
